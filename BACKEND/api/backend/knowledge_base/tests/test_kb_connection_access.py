from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from routers.kb_creator import (
    _load_accessible_run_or_404,
    _require_connection_access,
    _user_can_access_connection,
)


@pytest.mark.asyncio
async def test_require_connection_access_allows_read_only_user():
    db = AsyncMock()
    current_user = MagicMock(id=10)
    connection = MagicMock(id=5)

    with patch(
        "routers.kb_creator.get_accessible_connection_or_raise",
        new=AsyncMock(return_value=connection),
    ):
        result = await _require_connection_access(
            db,
            connection_id=5,
            current_user=current_user,
            write=False,
        )

    assert result is connection


@pytest.mark.asyncio
async def test_require_connection_access_rejects_read_only_for_write():
    db = AsyncMock()
    current_user = MagicMock(id=10)
    connection = MagicMock(id=5)

    with patch(
        "routers.kb_creator.get_accessible_connection_or_raise",
        new=AsyncMock(return_value=connection),
    ), patch(
        "routers.kb_creator.calculate_connection_permission",
        new=AsyncMock(return_value="read"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await _require_connection_access(
                db,
                connection_id=5,
                current_user=current_user,
                write=True,
            )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_require_connection_access_allows_edit_for_write():
    db = AsyncMock()
    current_user = MagicMock(id=10)
    connection = MagicMock(id=5)

    with patch(
        "routers.kb_creator.get_accessible_connection_or_raise",
        new=AsyncMock(return_value=connection),
    ), patch(
        "routers.kb_creator.calculate_connection_permission",
        new=AsyncMock(return_value="edit"),
    ):
        result = await _require_connection_access(
            db,
            connection_id=5,
            current_user=current_user,
            write=True,
        )

    assert result is connection


@pytest.mark.asyncio
async def test_user_can_access_connection_returns_false_on_denial():
    db = AsyncMock()

    with patch(
        "routers.kb_creator._require_connection_access",
        new=AsyncMock(side_effect=HTTPException(status_code=403, detail="denied")),
    ):
        allowed = await _user_can_access_connection(
            db,
            connection_id=99,
            current_user=MagicMock(id=1),
        )

    assert allowed is False


@pytest.mark.asyncio
async def test_load_accessible_run_checks_connection_permission():
    db = AsyncMock()
    current_user = MagicMock(id=10)
    run = MagicMock(connection_id=77)

    with patch(
        "routers.kb_creator._load_company_run_or_404",
        new=AsyncMock(return_value=run),
    ), patch(
        "routers.kb_creator._require_connection_access",
        new=AsyncMock(),
    ) as require_access:
        result = await _load_accessible_run_or_404(
            db,
            company_code="COMP1",
            run_id="run_abc",
            current_user=current_user,
            write=True,
        )

    assert result is run
    require_access.assert_awaited_once_with(
        db,
        connection_id=77,
        current_user=current_user,
        write=True,
    )
