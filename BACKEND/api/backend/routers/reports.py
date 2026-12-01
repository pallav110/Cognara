"""
Report Router - Core CRUD Operations

Extracted from main.py as part of refactoring (Chunk 1).
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, func
from sqlalchemy.orm import selectinload
from typing import List, Optional
from datetime import datetime, timezone
import json
import logging

from config.database import get_db
from core.dependencies import get_current_user
from services.audit_service import (
    log_report_created,
    log_report_updated,
    log_report_deleted,
)

logger = logging.getLogger(__name__)
from models import (
    User, Report, ReportWidget, ReportVersion, ReportChatMessage, ReportEmailSchedule, Chart, PinnedReport
)
from schemas import (
    ReportCreate, ReportUpdate, ReportConfigUpdate, ReportResponse, ReportListResponse,
    ReportListPageResponse, PinReportResponse,
    ShareReportRequest, ShareReportResponse,
    ScheduleReportEmailRequest, UpdateReportEmailScheduleRequest, ScheduleReportEmailResponse,
    ReportScheduleListItem, ScheduleFrequency
)
from utils.validation import extract_primary_email, validate_and_filter_emails
from services.scheduled_tasks import calculate_next_run
from services.csv import generate_report_csv
from services.email import send_report_csv_email
from services.pdf import generate_pdf_from_widgets, get_latest_report_summary_markdown
from utils.report_helpers import convert_report_to_response, format_dates_in_data


router = APIRouter(tags=["Reports"])


def log_error(message: str, error: Exception = None) -> None:
    """Log error messages to console."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if error:
        print(f"[{timestamp}] ERROR: {message} - {str(error)}")
    else:
        print(f"[{timestamp}] ERROR: {message}")


async def process_report_csv_share(
    report_id: int,
    recipient_emails: List[str],
    sender_user_id: int,
    sender_name: str,
    sender_email: str,
    custom_message: Optional[str] = None,
    custom_subject: Optional[str] = None
):
    """
    Background task to generate CSV and send emails.
    This runs asynchronously without blocking the API response.
    """
    print(f"🔄 Starting CSV generation for report {report_id}")

    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from config.settings import DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, DB_NAME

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

    async with async_session_factory() as db:
        try:
            print(f"📊 Generating CSV for report {report_id}...")
            csv_content, report_name = await generate_report_csv(
                report_id=report_id,
                user_id=sender_user_id,
                db=db
            )

            print(f"📧 Sending to {len(recipient_emails)} recipient(s)...")
            email_result = await send_report_csv_email(
                recipient_emails=recipient_emails,
                report_name=report_name,
                csv_content=csv_content,
                sender_name=sender_name,
                sender_email=sender_email,
                custom_message=custom_message,
                custom_subject=custom_subject
            )

            print(f"✅ Report CSV email sent successfully: {email_result}")

        except Exception as e:
            print(f"❌ Failed to process report share {report_id}: {str(e)}")
            import traceback
            traceback.print_exc()

        finally:
            await async_engine.dispose()


@router.post("/reports", response_model=ReportResponse, tags=["Reports"])
async def create_report_from_chart(
    report_data: ReportCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Creates a new report by duplicating a chart and formatting its data."""
    result = await db.execute(
        select(Chart).where(
            Chart.id == report_data.chart_id,
            Chart.user_id == current_user.id
        )
    )
    source_chart = result.scalar_one_or_none()
    if not source_chart:
        raise HTTPException(status_code=404, detail="Source chart not found.")

    try:
        chart_data_dict = json.loads(source_chart.chart_data)
        original_data = chart_data_dict.get("data", [])
        formatted_data = format_dates_in_data(original_data)
        chart_data_dict["data"] = formatted_data

        report_chart = Chart(
            user_id=current_user.id,
            connection_id=source_chart.connection_id,
            prompt=source_chart.prompt,
            chart_type="table",
            chart_data=json.dumps(chart_data_dict),
            title=source_chart.title,
            sql_query=source_chart.sql_query,
            table_name=source_chart.table_name
        )
        db.add(report_chart)
        await db.flush()

        new_report = Report(
            user_id=current_user.id,
            name=report_data.name,
            description=report_data.description,
            is_default=1 if report_data.is_default else 0
        )
        db.add(new_report)
        await db.flush()

        new_widget = ReportWidget(
            report_id=new_report.id,
            chart_id=report_chart.id,
            widget_type="table",
            title=source_chart.title or "Chart Data"
        )
        db.add(new_widget)

        initial_version = ReportVersion(
            report_id=new_report.id,
            chart_id=report_chart.id,
            sql_query=report_chart.sql_query,
            chart_data=report_chart.chart_data,
            widget_config_snapshot=new_widget.widget_config,
            triggering_prompt="Initial report creation"
        )
        db.add(initial_version)

        await db.commit()

        # ✅ AUDIT: Log report creation asynchronously
        after_state = {
            "name": new_report.name,
            "description": new_report.description,
            "is_default": new_report.is_default,
        }
        logger.info("Scheduling audit log: CREATE report#%s by user#%s", new_report.id, current_user.id)
        background_tasks.add_task(
            log_report_created,
            current_user.id, new_report.id, after_state
        )

        result = await db.execute(
            select(Report)
            .options(
                selectinload(Report.widgets).selectinload(ReportWidget.chart)
            )
            .where(Report.id == new_report.id)
        )
        full_report = result.scalar_one()

        return convert_report_to_response(full_report)

    except Exception as e:
        await db.rollback()
        log_error("Error creating report", e)
        raise HTTPException(status_code=500, detail=f"Failed to create report: {str(e)}")


@router.get("/reports", response_model=ReportListPageResponse, tags=["Reports"])
async def get_user_reports(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get a lightweight list of all reports for the current user."""
    try:
        stmt = (
            select(Report)
            .where(Report.user_id == current_user.id)
            .order_by(Report.created_at.desc())
        )
        result = await db.execute(stmt)
        reports = result.scalars().all()

        pin_stmt = select(PinnedReport.report_id).where(
            PinnedReport.user_id == current_user.id
        )
        pin_result = await db.execute(pin_stmt)
        pinned_ids = set(pin_result.scalars().all())

        all_responses = [
            ReportListResponse.from_orm(report, is_pinned=report.id in pinned_ids)
            for report in reports
        ]
        pinned = [report for report in all_responses if report.is_pinned]

        return ReportListPageResponse(pinned_reports=pinned, reports=all_responses)

    except Exception as e:
        log_error("Error fetching report list", e)
        raise HTTPException(status_code=500, detail="Could not retrieve reports.")


@router.post("/reports/{report_id}/pin", response_model=PinReportResponse, tags=["Reports"])
async def toggle_pin_report(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Toggle pin status for a report owned by the current user."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id,
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    pin_result = await db.execute(
        select(PinnedReport).where(
            PinnedReport.user_id == current_user.id,
            PinnedReport.report_id == report_id,
        )
    )
    existing_pin = pin_result.scalar_one_or_none()

    if existing_pin:
        await db.delete(existing_pin)
        await db.commit()
        return PinReportResponse(report_id=report_id, is_pinned=False)

    new_pin = PinnedReport(user_id=current_user.id, report_id=report_id)
    db.add(new_pin)
    await db.commit()
    return PinReportResponse(report_id=report_id, is_pinned=True)


@router.get("/reports/{report_id}", response_model=ReportResponse, tags=["Reports"])
async def get_report_by_id(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number, 1-indexed"),
    limit: int = Query(30, ge=1, le=100, description="Rows per page")
):
    """Get a specific report by its ID."""
    result = await db.execute(
        select(Report)
        .options(
            selectinload(Report.widgets).selectinload(ReportWidget.chart)
        )
        .where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    return convert_report_to_response(report, page=page, limit=limit)


@router.put("/reports/{report_id}", response_model=ReportResponse, tags=["Reports"])
async def update_report(
    report_id: int,
    report_update: ReportUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a report's name and/or description."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    try:
        # ✅ AUDIT: Capture BEFORE state
        before_state = {
            "name": report.name,
            "description": report.description,
        }

        report.name = report_update.name
        report.description = report_update.description
        report.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(report)

        # ✅ AUDIT: Capture AFTER state and schedule logging
        after_state = {
            "name": report.name,
            "description": report.description,
        }
        logger.info("Scheduling audit log: UPDATE report#%s by user#%s", report.id, current_user.id)
        background_tasks.add_task(
            log_report_updated,
            current_user.id, report.id, before_state, after_state
        )

        result = await db.execute(
            select(Report)
            .options(
                selectinload(Report.widgets).selectinload(ReportWidget.chart)
            )
            .where(Report.id == report.id)
        )
        full_report = result.scalar_one()

        return convert_report_to_response(full_report)

    except Exception as e:
        await db.rollback()
        log_error(f"Error updating report {report_id}", e)
        raise HTTPException(status_code=500, detail="Could not update the report.")


@router.delete("/reports/{report_id}", tags=["Reports"])
async def delete_report(
    report_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Deletes a report and its associated widgets."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    try:
        # ✅ AUDIT: Capture BEFORE state
        before_state = {
            "name": report.name,
            "description": report.description,
        }

        await db.execute(
            delete(ReportChatMessage).where(ReportChatMessage.report_id == report_id)
        )
        await db.execute(
            delete(ReportVersion).where(ReportVersion.report_id == report_id)
        )
        await db.execute(
            delete(ReportWidget).where(ReportWidget.report_id == report_id)
        )

        await db.delete(report)
        await db.commit()

        # ✅ AUDIT: Log delete asynchronously
        logger.info("Scheduling audit log: DELETE report#%s by user#%s", report_id, current_user.id)
        background_tasks.add_task(
            log_report_deleted,
            current_user.id, report_id, before_state
        )

        return {"message": "Report deleted successfully."}

    except Exception as e:
        await db.rollback()
        log_error(f"Error deleting report {report_id}", e)
        raise HTTPException(status_code=500, detail="Could not delete report.")


@router.put("/reports/{report_id}/config", response_model=ReportResponse, tags=["Reports"])
async def update_report_config(
    report_id: int,
    config_update: ReportConfigUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Updates the configuration for a report and creates a version snapshot before doing so."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    result = await db.execute(
        select(ReportWidget).where(ReportWidget.report_id == report_id)
    )
    widget = result.scalars().first()
    if not widget:
        raise HTTPException(status_code=404, detail="Could not find the content table for this report.")

    result = await db.execute(
        select(Chart).where(Chart.id == widget.chart_id)
    )
    chart = result.scalar_one_or_none()
    if not chart:
        raise HTTPException(status_code=404, detail="Associated chart data not found.")

    try:
        new_version = ReportVersion(
            report_id=report_id,
            chart_id=widget.chart_id,
            sql_query=chart.sql_query,
            chart_data=chart.chart_data,
            widget_config_snapshot=widget.widget_config,
            triggering_prompt="User changed report column order"
        )
        db.add(new_version)

        current_config = json.loads(widget.widget_config) if widget.widget_config else {}
        current_config["column_order"] = config_update.column_order
        widget.widget_config = json.dumps(current_config)
        widget.updated_at = datetime.now(timezone.utc)

        await db.commit()

        result = await db.execute(
            select(Report)
            .options(
                selectinload(Report.widgets).selectinload(ReportWidget.chart)
            )
            .where(Report.id == report.id)
        )
        full_report = result.scalar_one()

        return convert_report_to_response(full_report)

    except Exception as e:
        await db.rollback()
        log_error(f"Error updating report config for report {report_id}", e)
        raise HTTPException(status_code=500, detail="Failed to update report configuration.")


@router.post("/reports/{report_id}/refresh")
async def refresh_report_endpoint(
    report_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Trigger a refresh of all charts in the report."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    if not result.scalar_one_or_none():
        raise HTTPException(404, "Report not found")

    from services.chart_refresh import run_report_refresh_task
    background_tasks.add_task(run_report_refresh_task, report_id)
    return {"status": "queued", "message": "Report refresh started"}


@router.get("/reports/{report_id}/export-csv", tags=["Reports"])
async def export_report_csv(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Generate and download a CSV version of the report data.
    Stream the response to reduce memory usage.
    """
    try:
        result = await db.execute(
            select(Report)
            .options(selectinload(Report.widgets).selectinload(ReportWidget.chart))
            .where(Report.id == report_id)
        )
        report = result.scalar_one_or_none()

        if not report:
            raise HTTPException(status_code=404, detail="Report not found")

        if report.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not authorized to access this report")

        async def generate_report_csv_stream():
            from io import StringIO
            import csv
            from datetime import datetime
            import json as json_lib

            csv_buffer = StringIO()
            csv_writer = csv.writer(csv_buffer)

            def get_buffer_content():
                data = csv_buffer.getvalue()
                csv_buffer.seek(0)
                csv_buffer.truncate(0)
                return data

            csv_writer.writerow([f"Report: {report.name}"])
            csv_writer.writerow([f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"])
            csv_writer.writerow([])
            yield get_buffer_content()

            sorted_widgets = sorted(report.widgets, key=lambda w: w.position or 0)

            for widget in sorted_widgets:
                csv_writer.writerow([f"Widget: {widget.title}"])
                csv_writer.writerow([])
                yield get_buffer_content()

                chart_data = None
                if widget.chart and widget.chart.chart_data:
                    try:
                        chart_data = json_lib.loads(widget.chart.chart_data)
                    except (json_lib.JSONDecodeError, TypeError):
                        chart_data = widget.chart.chart_data

                if chart_data and isinstance(chart_data, dict):
                    if "data" in chart_data:
                        data = chart_data["data"]

                        if isinstance(data, list) and len(data) > 0:
                            if isinstance(data[0], dict):
                                headers = list(data[0].keys())
                                csv_writer.writerow(headers)
                                yield get_buffer_content()

                                for row in data:
                                    csv_writer.writerow([row.get(h, "") for h in headers])
                                    yield get_buffer_content()
                            else:
                                csv_writer.writerow(["Value"])
                                yield get_buffer_content()
                                for value in data:
                                    csv_writer.writerow([value])
                                    yield get_buffer_content()
                        elif isinstance(data, dict):
                            csv_writer.writerow(["Key", "Value"])
                            yield get_buffer_content()
                            for key, value in data.items():
                                csv_writer.writerow([key, value])
                                yield get_buffer_content()
                    elif "labels" in chart_data and "datasets" in chart_data:
                        labels = chart_data["labels"]
                        datasets = chart_data["datasets"]

                        headers = ["Label"]
                        for dataset in datasets:
                            dataset_label = dataset.get("label", "Data")
                            headers.append(dataset_label)

                        csv_writer.writerow(headers)
                        yield get_buffer_content()

                        for i, label in enumerate(labels):
                            row = [label]
                            for dataset in datasets:
                                data_values = dataset.get("data", [])
                                value = data_values[i] if i < len(data_values) else ""
                                row.append(value)
                            csv_writer.writerow(row)
                            yield get_buffer_content()
                    else:
                        csv_writer.writerow(["Key", "Value"])
                        yield get_buffer_content()
                        for key, value in chart_data.items():
                            if key not in ["type", "options"]:
                                csv_writer.writerow([key, value])
                                yield get_buffer_content()
                else:
                    csv_writer.writerow(["No data available for this widget"])
                    yield get_buffer_content()

                csv_writer.writerow([])
                csv_writer.writerow([])
                yield get_buffer_content()

        safe_name = "".join(
            c if c.isalnum() or c in (" ", "-", "_") else "_" for c in report.name
        ).strip()
        from datetime import datetime
        filename = f"{safe_name}_{datetime.now().strftime('%Y%m%d')}.csv"

        return StreamingResponse(
            generate_report_csv_stream(),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    except HTTPException:
        raise
    except Exception as e:
        log_error(f"Error generating Report CSV: {str(e)}", e)
        raise HTTPException(status_code=500, detail=f"Failed to generate CSV: {str(e)}")


@router.get("/reports/{report_id}/export/pdf", tags=["Reports"])
async def export_report_pdf(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Generate and download a PDF version of the report with the summary section at the end."""
    try:
        result = await db.execute(
            select(Report)
            .options(selectinload(Report.widgets).selectinload(ReportWidget.chart))
            .where(Report.id == report_id)
        )
        report = result.scalar_one_or_none()

        if not report:
            raise HTTPException(status_code=404, detail="Report not found")

        if report.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not authorized to access this report")

        widgets_data = []
        sorted_widgets = sorted(report.widgets, key=lambda widget: widget.position or 0)
        for index, widget in enumerate(sorted_widgets):
            chart_data = None
            if widget.chart and widget.chart.chart_data:
                try:
                    chart_data = json.loads(widget.chart.chart_data)
                except (json.JSONDecodeError, TypeError):
                    chart_data = {}

            widget_config = None
            if widget.widget_config:
                try:
                    widget_config = json.loads(widget.widget_config)
                except (json.JSONDecodeError, TypeError):
                    widget_config = {}

            effective_type = widget.widget_type
            if effective_type == "chart":
                effective_type = (chart_data or {}).get("type") or getattr(widget.chart, "chart_type", None) or "table"

            widgets_data.append({
                "id": widget.id,
                "title": widget.title,
                "widget_type": effective_type,
                "chart_type": getattr(widget.chart, "chart_type", None),
                "position_x": 0,
                "position_y": index,
                "width": 12,
                "height": 4,
                "chart_data": chart_data,
                "widget_config": widget_config,
            })

        report_summary = await get_latest_report_summary_markdown(db, report_id=report_id)
        if not report_summary:
            report_summary = report.description or ""

        pdf_buffer = generate_pdf_from_widgets(
            widgets_data,
            report.name,
            appendix_sections=[("Report Summary", report_summary)] if report_summary else None,
            include_all_table_rows=True,
            render_full_tables_in_appendix=True,
        )

        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="report_{report_id}_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf"'
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        log_error(f"Error generating Report PDF: {str(e)}", e)
        raise HTTPException(status_code=500, detail=f"Failed to generate PDF: {str(e)}")


@router.post(
    "/reports/{report_id}/share",
    response_model=ShareReportResponse,
    tags=["Reports"],
    summary="Share report as CSV via email",
    description="Generate report CSV and send to specified email addresses. Process runs in background."
)
async def share_report_csv(
    report_id: int,
    request: ShareReportRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Share a report as CSV via email.
    """
    stmt = select(Report).where(
        Report.id == report_id,
        Report.user_id == current_user.id
    )
    result = await db.execute(stmt)
    report = result.scalar_one_or_none()

    if not report:
        raise HTTPException(
            status_code=404,
            detail=f"Report with ID {report_id} not found or you don't have access to it"
        )

    all_emails = request.recipient_emails.copy()

    if request.include_sender:
        sender_email = current_user.email or current_user.notificationemail
        if sender_email:
            sender_email = extract_primary_email(sender_email)
            if sender_email and "@" in sender_email:
                all_emails.append(sender_email)

    all_emails = list(set([email.strip().lower() for email in all_emails if email and email.strip()]))

    if not all_emails:
        raise HTTPException(
            status_code=400,
            detail="No valid recipient email addresses provided"
        )

    print(f"🔍 Validating {len(all_emails)} email address(es)...")
    valid_emails, invalid_emails = await validate_and_filter_emails(
        all_emails,
        check_deliverability=True
    )

    if not valid_emails:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "No valid email addresses found",
                "invalid_emails": invalid_emails
            }
        )

    sender_name = current_user.name or current_user.username or f"User {current_user.id}"
    sender_email = extract_primary_email(
        current_user.email or current_user.notificationemail or ""
    ) or "[email protected]"

    from datetime import datetime
    task_id = f"report-share-{report_id}-{int(datetime.now().timestamp())}"

    background_tasks.add_task(
        process_report_csv_share,
        report_id=report_id,
        recipient_emails=valid_emails,
        sender_user_id=current_user.id,
        sender_name=sender_name,
        sender_email=sender_email,
        custom_message=request.custom_message,
        custom_subject=request.custom_subject
    )

    print(f"✅ Task queued: {task_id} for {len(valid_emails)} recipient(s)")

    response_message = f"Report CSV is being generated and will be sent to {len(valid_emails)} recipient(s)"
    if invalid_emails:
        response_message += f". Note: {len(invalid_emails)} invalid email(s) were skipped."

    return ShareReportResponse(
        success=True,
        message=response_message,
        total_recipients=len(valid_emails),
        valid_emails=valid_emails,
        invalid_emails=invalid_emails if invalid_emails else None,
        task_id=task_id
    )


@router.get(
    "/reports/schedules",
    response_model=List[ReportScheduleListItem],
    tags=["Reports", "Scheduled Emails"],
    summary="List user report email schedules"
)
async def list_user_report_schedules(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all scheduled report emails for the current user."""
    result = await db.execute(
        select(ReportEmailSchedule)
        .options(selectinload(ReportEmailSchedule.report))
        .where(ReportEmailSchedule.user_id == current_user.id)
        .order_by(ReportEmailSchedule.next_run_at.asc())
    )
    schedules = result.scalars().all()

    items = []
    for s in schedules:
        try:
            recipient_emails = json.loads(s.recipient_emails)
            recipient_count = len(recipient_emails)
        except Exception:
            recipient_emails = []
            recipient_count = 0

        items.append(ReportScheduleListItem(
            id=s.id,
            report_id=s.report_id,
            report_name=s.report.name if s.report else "Unknown",
            frequency=s.frequency,
            schedule_time=s.schedule_time,
            timezone=s.timezone,
            next_run_at=s.next_run_at,
            last_sent_at=s.last_sent_at,
            is_active=bool(s.is_active),
            recipient_count=recipient_count,
            recipient_emails=recipient_emails
        ))

    return items


@router.get(
    "/reports/scheduled-emails/timezones",
    tags=["Reports", "Scheduled Emails"],
    summary="Get supported timezones for report scheduling"
)
async def get_supported_timezones():
    """Returns a list of all IANA timezones and a prioritized list of common ones."""
    try:
        import zoneinfo
        all_tz = sorted(list(zoneinfo.available_timezones()))

        # Priority timezones for the top of the dropdown
        common_tz = [
            "UTC",
            "Asia/Kolkata",
            "America/New_York",
            "America/Los_Angeles",
            "Europe/London",
            "Europe/Paris",
            "Asia/Dubai",
            "Asia/Singapore",
            "Australia/Sydney"
        ]

        # Filter common_tz to only include those actually in all_tz
        common_tz = [tz for tz in common_tz if tz in all_tz]

        return {
            "common": common_tz,
            "all": all_tz
        }
    except Exception as e:
        log_error("Error fetching timezones", e)
        raise HTTPException(status_code=500, detail="Could not retrieve timezone list.")


@router.post(
    "/reports/{report_id}/schedule-email",
    response_model=ScheduleReportEmailResponse,
    tags=["Reports", "Scheduled Emails"],
    summary="Create a scheduled email for a report"
)
async def create_report_email_schedule(
    report_id: int,
    request: ScheduleReportEmailRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Create a scheduled email delivery for a report.
    """
    if request.report_id != report_id:
        raise HTTPException(status_code=400, detail="Report ID mismatch")

    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()

    if not report:
        raise HTTPException(
            status_code=404,
            detail=f"Report with ID {report_id} not found or you don't have access"
        )

    valid_emails, invalid_emails = await validate_and_filter_emails(
        request.recipient_emails,
        check_deliverability=True
    )

    if not valid_emails:
        raise HTTPException(
            status_code=400,
            detail={"message": "No valid email addresses found", "invalid_emails": invalid_emails}
        )

    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(request.timezone)
    except Exception:
        tz = ZoneInfo("UTC")

    now_local = datetime.now(timezone.utc).astimezone(tz)

    day_of_week = None
    day_of_month = None

    if request.frequency == ScheduleFrequency.WEEKLY:
        day_of_week = now_local.weekday()
    elif request.frequency == ScheduleFrequency.MONTHLY:
        day_of_month = now_local.day

    next_run = calculate_next_run(
        frequency=request.frequency.value,
        schedule_time=request.schedule_time,
        timezone_str=request.timezone,
        day_of_week=day_of_week,
        day_of_month=day_of_month
    )

    schedule = ReportEmailSchedule(
        report_id=report_id,
        user_id=current_user.id,
        recipient_emails=json.dumps(valid_emails),
        include_sender=1 if request.include_sender else 0,
        frequency=request.frequency.value,
        schedule_time=request.schedule_time,
        day_of_week=day_of_week,
        day_of_month=day_of_month,
        timezone=request.timezone,
        custom_subject=request.custom_subject,
        custom_message=request.custom_message,
        is_active=1,
        next_run_at=next_run
    )

    db.add(schedule)
    await db.commit()
    await db.refresh(schedule)

    # Enqueue on Celery with ETA — executes on the worker at next_run, not in the API container
    from services.job_dispatcher import dispatch_report_email
    await dispatch_report_email(schedule.id, run_at=next_run)

    print(f"✅ Created report email schedule {schedule.id} for report {report_id}, ETA={next_run}")

    return ScheduleReportEmailResponse(
        success=True,
        message=f"Report email scheduled successfully. First delivery at {next_run.strftime('%Y-%m-%d %H:%M')} UTC",
        schedule_id=schedule.id,
        next_run_at=next_run,
        valid_emails=valid_emails,
        invalid_emails=invalid_emails if invalid_emails else None
    )


@router.get(
    "/reports/{report_id}/schedule-email",
    response_model=List[ReportScheduleListItem],
    tags=["Reports", "Scheduled Emails"],
    summary="Get all schedules for a report"
)
async def get_report_email_schedules(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all email schedules for a specific report."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()

    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    result = await db.execute(
        select(ReportEmailSchedule)
        .where(ReportEmailSchedule.report_id == report_id)
        .order_by(ReportEmailSchedule.created_at.desc())
    )
    schedules = result.scalars().all()

    items = []
    for s in schedules:
        try:
            recipient_emails = json.loads(s.recipient_emails)
            recipient_count = len(recipient_emails)
        except Exception:
            recipient_emails = []
            recipient_count = 0

        items.append(ReportScheduleListItem(
            id=s.id,
            report_id=s.report_id,
            report_name=report.name,
            frequency=s.frequency,
            schedule_time=s.schedule_time,
            timezone=s.timezone,
            next_run_at=s.next_run_at,
            last_sent_at=s.last_sent_at,
            is_active=bool(s.is_active),
            recipient_count=recipient_count,
            recipient_emails=recipient_emails
        ))

    return items


@router.put(
    "/reports/{report_id}/schedule-email/{schedule_id}",
    response_model=ScheduleReportEmailResponse,
    tags=["Reports", "Scheduled Emails"],
    summary="Update a scheduled email"
)
async def update_report_email_schedule(
    report_id: int,
    schedule_id: int,
    request: UpdateReportEmailScheduleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update an existing email schedule."""
    result = await db.execute(
        select(ReportEmailSchedule).where(
            ReportEmailSchedule.id == schedule_id,
            ReportEmailSchedule.report_id == report_id,
            ReportEmailSchedule.user_id == current_user.id
        )
    )
    schedule = result.scalar_one_or_none()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    valid_emails = []
    invalid_emails = []

    if request.recipient_emails is not None:
        valid_emails, invalid_emails = await validate_and_filter_emails(
            request.recipient_emails,
            check_deliverability=True
        )
        if not valid_emails:
            raise HTTPException(status_code=400, detail="No valid emails provided")
        schedule.recipient_emails = json.dumps(valid_emails)

    if request.include_sender is not None:
        schedule.include_sender = 1 if request.include_sender else 0

    if request.frequency is not None:
        schedule.frequency = request.frequency.value

    if request.schedule_time is not None:
        schedule.schedule_time = request.schedule_time

    if request.timezone is not None:
        schedule.timezone = request.timezone

    if request.custom_subject is not None:
        schedule.custom_subject = request.custom_subject

    if request.custom_message is not None:
        schedule.custom_message = request.custom_message

    if request.is_active is not None:
        schedule.is_active = 1 if request.is_active else 0

    if any([request.frequency, request.schedule_time, request.timezone]):
        schedule.next_run_at = calculate_next_run(
            frequency=schedule.frequency,
            schedule_time=schedule.schedule_time,
            timezone_str=schedule.timezone,
            day_of_week=schedule.day_of_week,
            day_of_month=schedule.day_of_month
        )

    schedule.updated_at = datetime.now()

    await db.commit()
    await db.refresh(schedule)

    # Re-enqueue with the (possibly new) ETA so the worker fires at the correct time
    if schedule.is_active and schedule.next_run_at:
        from services.job_dispatcher import dispatch_report_email
        await dispatch_report_email(schedule.id, run_at=schedule.next_run_at)

    try:
        current_emails = json.loads(schedule.recipient_emails)
    except Exception:
        current_emails = []

    return ScheduleReportEmailResponse(
        success=True,
        message="Schedule updated successfully",
        schedule_id=schedule.id,
        next_run_at=schedule.next_run_at,
        valid_emails=current_emails,
        invalid_emails=invalid_emails if invalid_emails else None
    )


@router.delete(
    "/reports/{report_id}/schedule-email/{schedule_id}",
    tags=["Reports", "Scheduled Emails"],
    summary="Delete a scheduled email"
)
async def delete_report_email_schedule(
    report_id: int,
    schedule_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete (permanently) an email schedule."""
    result = await db.execute(
        select(ReportEmailSchedule).where(
            ReportEmailSchedule.id == schedule_id,
            ReportEmailSchedule.report_id == report_id,
            ReportEmailSchedule.user_id == current_user.id
        )
    )
    schedule = result.scalar_one_or_none()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    await db.delete(schedule)
    await db.commit()

    return {"message": "Schedule deleted successfully", "schedule_id": schedule_id}


# =============================================================================
# Report Versioning Endpoints
# =============================================================================

@router.post("/reports/revert/{version_id}", response_model=ReportResponse, tags=["Reports - Versioning"])
async def revert_report_to_version(
    version_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Reverts a report to a specific previous version by restoring the SQL query, chart data, and widget config.
    """
    result = await db.execute(
        select(ReportVersion).where(ReportVersion.id == version_id)
    )
    version = result.scalar_one_or_none()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found.")

    result = await db.execute(
        select(Report).where(
            Report.id == version.report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found or you don't have permission.")

    result = await db.execute(
        select(ReportWidget).where(ReportWidget.report_id == version.report_id)
    )
    widget = result.scalars().first()
    if not widget:
        raise HTTPException(status_code=404, detail="Report content could not be found.")

    result = await db.execute(
        select(Chart).where(Chart.id == widget.chart_id)
    )
    chart = result.scalar_one_or_none()
    if not chart:
        raise HTTPException(status_code=404, detail="Associated chart data not found.")

    try:
        widget.widget_config = version.widget_config_snapshot
        chart.sql_query = version.sql_query
        chart.chart_data = version.chart_data
        chart.updated_at = datetime.now(timezone.utc)

        await db.commit()

        result = await db.execute(
            select(Report)
            .options(
                selectinload(Report.widgets).selectinload(ReportWidget.chart)
            )
            .where(Report.id == report.id)
        )
        full_report = result.scalar_one()

        return convert_report_to_response(full_report)

    except Exception as e:
        await db.rollback()
        log_error(f"Error reverting report to version {version_id}", e)
        raise HTTPException(status_code=500, detail="Failed to revert report.")


@router.get("/reports/{report_id}/versions", tags=["Reports - Versioning"])
async def get_report_versions(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get the version history for a specific report."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    stmt = (
        select(ReportVersion)
        .where(ReportVersion.report_id == report_id)
        .order_by(ReportVersion.created_at.desc())
    )
    result = await db.execute(stmt)
    versions = result.scalars().all()

    return versions


@router.get("/reports/{report_id}/versions/detailed", tags=["Reports - Versioning"])
async def get_detailed_report_versions(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get detailed version history with change information."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    stmt = (
        select(ReportVersion)
        .where(ReportVersion.report_id == report_id)
        .order_by(ReportVersion.created_at.desc())
    )
    result = await db.execute(stmt)
    versions = result.scalars().all()

    return {
        "versions": versions,
        "total_versions": len(versions),
        "can_undo": len(versions) > 0,
        "report_id": report_id
    }


@router.post("/reports/{report_id}/undo", response_model=ReportResponse, tags=["Reports - Versioning"])
async def undo_last_modification(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Undo the last modification by restoring the previous version."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    result = await db.execute(
        select(ReportVersion)
        .where(ReportVersion.report_id == report_id)
        .order_by(ReportVersion.created_at.desc())
    )
    latest_version = result.scalars().first()
    if not latest_version:
        raise HTTPException(status_code=404, detail="No previous version found to undo to.")

    result = await db.execute(
        select(ReportWidget).where(ReportWidget.report_id == report_id)
    )
    widget = result.scalars().first()

    result = await db.execute(
        select(Chart).where(Chart.id == widget.chart_id)
    )
    chart = result.scalar_one_or_none()

    if not widget or not chart:
        raise HTTPException(status_code=404, detail="Report content could not be found.")

    try:
        widget.widget_config = latest_version.widget_config_snapshot
        chart.sql_query = latest_version.sql_query
        chart.chart_data = latest_version.chart_data
        chart.updated_at = datetime.now(timezone.utc)

        await db.commit()

        result = await db.execute(
            select(Report)
            .options(
                selectinload(Report.widgets).selectinload(ReportWidget.chart)
            )
            .where(Report.id == report.id)
        )
        full_report = result.scalar_one()

        return convert_report_to_response(full_report)

    except Exception as e:
        await db.rollback()
        log_error(f"Error undoing last modification for report {report_id}", e)
        raise HTTPException(status_code=500, detail="Could not undo the last modification.")


@router.get("/reports/{report_id}/can-undo", tags=["Reports - Versioning"])
async def can_undo_modification(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Check if the report can be undone (has previous versions)."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    result = await db.execute(
        select(ReportWidget).where(ReportWidget.report_id == report_id)
    )
    report_widget = result.scalars().first()
    if not report_widget or not report_widget.chart_id:
        raise HTTPException(status_code=404, detail="Report chart not found.")

    result = await db.execute(
        select(Chart).where(Chart.id == report_widget.chart_id)
    )
    chart = result.scalar_one_or_none()
    if not chart:
        raise HTTPException(status_code=404, detail="Chart not found.")

    count_stmt = select(func.count()).select_from(ReportVersion).where(
        ReportVersion.report_id == report_id
    )
    count_result = await db.execute(count_stmt)
    version_count = count_result.scalar()

    return {
        "report_id": report_id,
        "current_sql_query": chart.sql_query,
        "current_chart_data": chart.chart_data,
        "last_updated": chart.updated_at,
        "has_versions": version_count > 0
    }


@router.get("/reports/{report_id}/current-state", tags=["Reports - Versioning"])
async def get_report_current_state(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get the current state of a report for comparison with versions."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    result = await db.execute(
        select(ReportWidget).where(ReportWidget.report_id == report_id)
    )
    report_widget = result.scalars().first()
    if not report_widget or not report_widget.chart_id:
        raise HTTPException(status_code=404, detail="Report chart not found.")

    result = await db.execute(
        select(Chart).where(Chart.id == report_widget.chart_id)
    )
    chart = result.scalar_one_or_none()
    if not chart:
        raise HTTPException(status_code=404, detail="Chart not found.")

    return {
        "report_id": report_id,
        "current_sql_query": chart.sql_query,
        "current_chart_data": chart.chart_data,
        "last_updated": chart.updated_at,
        "has_versions": await db.scalar(
            select(func.count()).select_from(ReportVersion).where(
                ReportVersion.report_id == report_id
            )
        ) > 0
    }


@router.get("/reports/{report_id}/versions/compare", tags=["Reports - Versioning"])
async def compare_report_versions(
    report_id: int,
    version1_id: int = Query(..., description="First version ID to compare"),
    version2_id: int = Query(..., description="Second version ID to compare"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Compare two versions of a report to see the differences."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    result = await db.execute(
        select(ReportVersion).where(ReportVersion.id == version1_id)
    )
    version1 = result.scalar_one_or_none()

    result = await db.execute(
        select(ReportVersion).where(ReportVersion.id == version2_id)
    )
    version2 = result.scalar_one_or_none()

    if not version1 or not version2:
        raise HTTPException(status_code=404, detail="One or both versions not found.")

    result = await db.execute(
        select(ReportWidget).where(ReportWidget.report_id == report_id)
    )
    report_widget = result.scalars().first()
    if not report_widget or not report_widget.chart_id:
        raise HTTPException(status_code=404, detail="Report chart not found.")

    result = await db.execute(
        select(Chart).where(Chart.id == report_widget.chart_id)
    )
    chart = result.scalar_one_or_none()
    if not chart:
        raise HTTPException(status_code=404, detail="Chart not found.")

    try:
        differences = {
            "sql_query_changed": version1.sql_query != version2.sql_query,
            "chart_data_changed": version1.chart_data != version2.chart_data,
            "config_changed": version1.widget_config_snapshot != version2.widget_config_snapshot
        }

        if differences["chart_data_changed"]:
            try:
                data1 = json.loads(version1.chart_data) if version1.chart_data else {}
                data2 = json.loads(version2.chart_data) if version2.chart_data else {}
                differences["data_summary1"] = {
                    "datapoints": len(data1.get("data", [])),
                    "chart_type": data1.get("type", "unknown"),
                    "title": data1.get("title", "No title")
                }
                differences["data_summary2"] = {
                    "datapoints": len(data2.get("data", [])),
                    "chart_type": data2.get("type", "unknown"),
                    "title": data2.get("title", "No title")
                }
            except json.JSONDecodeError:
                differences["data_summary_error"] = "Could not parse chart data for comparison"

        return {
            "report_id": report_id,
            "version1": {
                "id": version1.id,
                "created_at": version1.created_at,
                "triggering_prompt": version1.triggering_prompt
            },
            "version2": {
                "id": version2.id,
                "created_at": version2.created_at,
                "triggering_prompt": version2.triggering_prompt
            },
            "differences": differences
        }

    except Exception as e:
        log_error(f"Error comparing versions for report {report_id}", e)
        raise HTTPException(status_code=500, detail="Could not compare versions.")


@router.post("/reports/{report_id}/versions/cleanup", tags=["Reports - Versioning"])
async def cleanup_report_versions(
    report_id: int,
    keep_versions: int = Query(10, description="Number of recent versions to keep"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Clean up old versions, keeping only the most recent ones."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found or you don't have permission to edit it.")

    try:
        stmt = (
            select(ReportVersion)
            .where(ReportVersion.report_id == report_id)
            .order_by(ReportVersion.created_at.desc())
        )
        result = await db.execute(stmt)
        all_versions = result.scalars().all()

        if len(all_versions) <= keep_versions:
            return {
                "message": f"No cleanup needed. Report has {len(all_versions)} versions, keeping all.",
                "versions_kept": len(all_versions),
                "versions_deleted": 0
            }

        versions_to_keep = all_versions[:keep_versions]
        versions_to_delete = all_versions[keep_versions:]

        for version in versions_to_delete:
            await db.delete(version)

        await db.commit()

        return {
            "message": f"Cleanup completed. Kept {len(versions_to_keep)} recent versions, deleted {len(versions_to_delete)} old versions.",
            "versions_kept": len(versions_to_keep),
            "versions_deleted": len(versions_to_delete),
            "oldest_version_kept": versions_to_keep[-1].created_at if versions_to_keep else None
        }

    except Exception as e:
        await db.rollback()
        log_error(f"Error during version cleanup for report {report_id}", e)
        raise HTTPException(status_code=500, detail=f"Failed to cleanup versions: {str(e)}")


@router.delete("/reports/{report_id}/versions/{version_id}", tags=["Reports - Versioning"])
async def delete_report_version(
    report_id: int,
    version_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a specific report version."""
    try:
        result = await db.execute(
            select(ReportVersion).where(
                ReportVersion.id == version_id,
                ReportVersion.report_id == report_id
            )
        )
        version = result.scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="Version not found")

        await db.delete(version)
        await db.commit()

        return {
            "message": "Version deleted successfully",
            "success": True,
            "deleted_version_id": version_id
        }

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log_error(f"Error deleting report version {version_id} for report {report_id}", e)
        raise HTTPException(status_code=500, detail=f"Failed to delete version: {str(e)}")


@router.get("/reports/{report_id}/versions/stats", tags=["Reports - Versioning"])
async def get_report_version_stats(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get statistics about versions for a report."""
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    stmt = (
        select(ReportVersion)
        .where(ReportVersion.report_id == report_id)
        .order_by(ReportVersion.created_at.asc())
    )
    result = await db.execute(stmt)
    versions = result.scalars().all()

    if not versions:
        return {
            "report_id": report_id,
            "total_versions": 0,
            "first_version": None,
            "latest_version": None,
            "version_frequency": "No versions",
            "storage_estimate": "0 KB"
        }

    total_versions = len(versions)
    first_version = versions[0]
    latest_version = versions[-1]

    total_chars = sum(len(str(v.chart_data or "")) for v in versions)
    storage_kb = total_chars / 1024
    storage_estimate = f"{storage_kb:.1f} KB"

    return {
        "report_id": report_id,
        "total_versions": total_versions,
        "first_version": {
            "id": first_version.id,
            "created_at": first_version.created_at,
            "triggering_prompt": first_version.triggering_prompt
        },
        "latest_version": {
            "id": latest_version.id,
            "created_at": latest_version.created_at,
            "triggering_prompt": latest_version.triggering_prompt
        },
        "version_frequency": "Regular",
        "storage_estimate": storage_estimate,
        "can_cleanup": total_versions > 10
    }