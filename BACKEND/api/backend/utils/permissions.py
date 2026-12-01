from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import instance_state

from models import User, Dashboard, Connection, DashboardWidget, Chart, Report

# Permission Hierarchy (Higher index = higher privilege)
PERMISSION_LEVELS = {'none': 0, 'read': 1, 'edit': 2, 'delete': 3}

CONNECTION_VISIBILITY_PERSONAL = 'personal'
CONNECTION_VISIBILITY_COMPANY_SHARED = 'company_shared'


async def _connection_owner_company(connection: Connection, db: AsyncSession) -> Optional[str]:
    company_code = getattr(connection, "company_code", None)
    if company_code:
        return company_code

    state = instance_state(connection)
    if 'owner' in state.unloaded:
        result = await db.execute(select(User.company_id).where(User.id == connection.user_id))
        return result.scalar_one_or_none()
    return connection.owner.company_id if connection.owner else None


def _same_company(user: User, owner_company: Optional[str]) -> bool:
    if not user.company_id or not owner_company:
        return False
    return user.company_id == owner_company


async def _report_owner_company(report: Report, db: AsyncSession) -> Optional[str]:
    """The company that owns `report`.

    `Report` has no `company_id` column -- the tenant is derived from the
    owner, exactly like `Dashboard`.
    """
    try:
        state = instance_state(report)
    except Exception:
        # Not a live ORM instance (e.g. a detached or test double) -- fall
        # back to the owner relation if present, else query by user_id.
        state = None
    if state is None or 'owner' in state.unloaded:
        result = await db.execute(select(User.company_id).where(User.id == report.user_id))
        return result.scalar_one_or_none()
    return report.owner.company_id if report.owner else None


async def calculate_report_permission(
    user: User, report: Report, db: AsyncSession
) -> Optional[str]:
    """Effective permission for `user` on `report`.

    Mirrors `calculate_effective_permission` for dashboards: the owner has
    full access, superadmins are cross-company by design, and an ordinary
    company admin is only an admin *within their own company*.

    The previous check in `routers/report_ai.py` was
    `report.user_id != current_user.id and not current_user.is_admin()`,
    which let a company admin read and modify any tenant's report. Reports
    embed data from the tenant's own database, so that is a cross-tenant
    data disclosure.
    """
    if report.user_id == user.id:
        return 'delete'
    if user.is_superadmin():
        return 'delete'

    owner_company = await _report_owner_company(report, db)
    if not _same_company(user, owner_company):
        return None

    if user.is_admin():
        return 'delete'
    return None


async def calculate_effective_permission(user: User, dashboard: Dashboard, db: AsyncSession) -> Optional[str]:
    """
    Calculate the effective permission level for a user on a dashboard.
    Returns: 'read', 'edit', 'delete', or None (no access).
    """
    # Step 1: Owner gets delete access automatically
    if dashboard.user_id == user.id:
        return 'delete'
        
    # Step 2: Admin check - Must belong to the same company as the dashboard owner
    if user.is_superadmin():
        return 'delete'
        
    state = instance_state(dashboard)
    
    # Check if the 'owner' relation is loaded to avoid N+1 queries if possible
    if 'owner' in state.unloaded:
        # Query the user's company directly
        result = await db.execute(select(User.company_id).where(User.id == dashboard.user_id))
        owner_company_id = result.scalar_one_or_none()
    else:
        owner_company_id = dashboard.owner.company_id if dashboard.owner else None
        
    # Strict company segregation logic
    if user.company_id != owner_company_id:
        return None
        
    if user.is_admin():
        return 'delete'
    
    # Step 2: Check user-specific permissions (highest priority after owner)
    user_perms = dashboard.get_user_permissions()
    if user.id in user_perms:
        perm = user_perms[user.id].lower()
        if perm == 'none':
            return None
        return perm
    
    # Step 3: Role visibility check
    user_roles = set(user.get_roles())
    visible_roles = set(dashboard.get_visible_roles())
    
    if user_roles.intersection(visible_roles):
        return 'read'
    
    # Step 4: Public dashboard fallback
    if dashboard.is_public == 1:
        return 'read'
    
    return None


async def _connection_dashboard_inherited_read(
    user: User,
    connection: Connection,
    db: AsyncSession,
) -> bool:
    stmt = (
        select(Dashboard)
        .join(DashboardWidget, Dashboard.id == DashboardWidget.dashboard_id)
        .join(Chart, DashboardWidget.chart_id == Chart.id)
        .where(Chart.connection_id == connection.id)
        .distinct()
    )
    result = await db.execute(stmt)
    related_dashboards = result.scalars().all()

    for dashboard in related_dashboards:
        dashboard_perm = await calculate_effective_permission(user, dashboard, db)
        if dashboard_perm in ['edit', 'delete']:
            return True
    return False


async def calculate_connection_permission(user: User, connection: Connection, db: AsyncSession) -> Optional[str]:
    """
    Calculate effective permission for a database connection.
    Supports: Ownership, company scope, admin, user grants, company-shared visibility,
    role-based sharing, and inherited access from dashboards.
    """
    if connection.user_id == user.id:
        return 'delete'

    if user.is_superadmin():
        return 'delete'

    owner_company = await _connection_owner_company(connection, db)
    if not _same_company(user, owner_company):
        return None

    if user.is_admin():
        return 'delete'

    user_perms = connection.get_user_permissions()
    if user.id in user_perms:
        perm = user_perms[user.id].lower()
        if perm == 'none':
            return None
        if perm in PERMISSION_LEVELS:
            return perm
        return 'read'

    visibility = getattr(connection, "visibility", None) or CONNECTION_VISIBILITY_PERSONAL
    if visibility == CONNECTION_VISIBILITY_COMPANY_SHARED:
        return 'read'

    user_roles = set(user.get_roles())
    allowed_roles = set(connection.get_role_permissions())
    if user_roles.intersection(allowed_roles):
        return 'read'

    if await _connection_dashboard_inherited_read(user, connection, db):
        return 'read'

    return None


async def get_accessible_connection_or_raise(
    db: AsyncSession,
    *,
    connection_id: int,
    current_user: User,
    detail: str = "Connection not found or access denied",
) -> Connection:
    """Load a non-deleted connection the user may query (read or higher).

    Tres-proxy users don't pick a connection_id the normal way — their DB
    access is resolved globally from the TRES_PROXY_USER_IDS allow-list, not
    by id — so fall back to their auto-provisioned proxy connection when no
    connection_id-based match is found.
    """
    from fastapi import HTTPException

    if connection_id > 0:
        result = await db.execute(
            select(Connection).where(
                Connection.id == connection_id,
                Connection.is_deleted == 0,
            )
        )
        connection = result.scalar_one_or_none()
        if connection:
            permission = await calculate_connection_permission(current_user, connection, db)
            if not permission:
                raise HTTPException(status_code=403, detail=detail)
            return connection

    from services.tres_proxy import resolve_user_tres_proxy_connection

    proxy_connection = await resolve_user_tres_proxy_connection(db, current_user)
    if proxy_connection is not None:
        return proxy_connection

    if connection_id <= 0:
        raise HTTPException(status_code=400, detail="Invalid connection_id")
    raise HTTPException(status_code=403, detail=detail)
