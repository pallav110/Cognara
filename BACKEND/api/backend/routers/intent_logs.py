"""
Intent Logs API

Exposes the structured intent log (one row per user query) that the
nlsql pipeline writes to a single CSV object in S3.  Admin-only.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response

from core.dependencies import require_admin
from models import User
from nlsql.intent_csv_logger import read_intent_csv_bytes

router = APIRouter(prefix="/intent-logs", tags=["Observability"])


@router.get("", summary="Download intent logs CSV")
async def download_intent_logs(current_user: User = Depends(require_admin)) -> Response:
    """
    Download the full intent-log CSV from S3 as a file attachment.

    Returns 404 if no rows have been logged yet, and 503 if S3 storage is not
    configured on this deployment.
    """
    try:
        data = read_intent_csv_bytes()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to fetch intent logs: {exc}")

    if not data:
        raise HTTPException(status_code=404, detail="No intent logs found yet")

    filename = f"intent_logs_{datetime.now():%Y%m%d_%H%M%S}.csv"
    return Response(
        content=data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
