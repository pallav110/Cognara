"""
Purge all users NOT in the keep list and delete all their associated data.

Run from the backend directory:
    python scripts/purge_test_users.py [--dry-run]

Pass --dry-run to see which users WOULD be deleted without touching the DB.
"""
import asyncio
import sys
import os

# Add backend dir to path so config/models resolve the same way as the app
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select, delete as sql_delete, update as sql_update

# Load .env before importing settings
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from config.settings import DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, DB_NAME
from models import (
    User,
    WorkCategory, WorkDepartment, OrganizationOnboardingProfile,
    GlobalRuntimeSetting, UserDepartmentAssignment, WorkTask,
    PersonaVersion, TaskActivity, AgentRun, AgentStep, AgentEvent,
    FileAsset, FileParseJob, FileRefreshRun, FileQueryAudit,
    UserPersonaPreference, ShopifyInstallation, ShopifyIngestion,
    AlertDefinition, DashboardChatSession, DashboardChatMessage,
    DashboardVersion, DashboardWidget, Dashboard, ChatSession,
    ChatMessage, Chart, ReportWidget, ReportVersion, ReportChatMessage,
    Report, ReportEmailSchedule, Feedback, Connection,
    ConnectionTablePreference, TableInfo,
)

# ── Emails to KEEP ────────────────────────────────────────────────────────────
KEEP_EMAILS = {
    "superadmin@spxbiaidemo.com",
    "vikash@maven.com",
    "maven-13may@yopmail.com",
    "saarthi@spxbiai.com",
    "maven013@maven.com",
    "superadmin@spxbiai.com",
    "admin@google.com",
    "tres@google.com",
    "tres@spxbiai.com",
}
# ─────────────────────────────────────────────────────────────────────────────


def _del(model, cond):
    return sql_delete(model).where(cond).execution_options(synchronize_session=False)


def _null(model, cond, **vals):
    return sql_update(model).where(cond).values(**vals).execution_options(synchronize_session=False)


async def _purge_user_data(db: AsyncSession, user_id: int) -> None:
    """Delete a user and every row that references them, in dependency order."""

    # ── Phase 1: NULL OUT nullable NO-ACTION FKs pointing to this user ──────
    await db.execute(_null(WorkCategory, WorkCategory.created_by_user_id == user_id, created_by_user_id=None))
    await db.execute(_null(WorkDepartment, WorkDepartment.created_by_user_id == user_id, created_by_user_id=None))
    await db.execute(_null(OrganizationOnboardingProfile, OrganizationOnboardingProfile.primary_admin_user_id == user_id, primary_admin_user_id=None))
    await db.execute(_null(OrganizationOnboardingProfile, OrganizationOnboardingProfile.created_by_user_id == user_id, created_by_user_id=None))
    await db.execute(_null(GlobalRuntimeSetting, GlobalRuntimeSetting.updated_by == user_id, updated_by=None))
    await db.execute(_null(UserDepartmentAssignment, UserDepartmentAssignment.assigned_by_user_id == user_id, assigned_by_user_id=None))
    await db.execute(_null(WorkTask, WorkTask.assignee_user_id == user_id, assignee_user_id=None))
    await db.execute(_null(PersonaVersion, PersonaVersion.created_by_user_id == user_id, created_by_user_id=None))
    await db.execute(_null(TaskActivity, TaskActivity.actor_user_id == user_id, actor_user_id=None))
    await db.execute(_null(AgentEvent, AgentEvent.actor_user_id == user_id, actor_user_id=None))
    await db.execute(_null(FileAsset, FileAsset.user_id == user_id, user_id=None))
    await db.execute(_null(FileParseJob, FileParseJob.triggered_by_user_id == user_id, triggered_by_user_id=None))
    await db.execute(_null(FileRefreshRun, FileRefreshRun.triggered_by_user_id == user_id, triggered_by_user_id=None))
    await db.execute(_null(FileQueryAudit, FileQueryAudit.executed_by_user_id == user_id, executed_by_user_id=None))

    # Null AgentStep.blocking_task_id for tasks owned by this user
    user_task_ids = (await db.execute(
        select(WorkTask.id).where(WorkTask.created_by_user_id == user_id)
    )).scalars().all()
    if user_task_ids:
        await db.execute(_null(AgentStep, AgentStep.blocking_task_id.in_(user_task_ids), blocking_task_id=None))

    # ── Phase 2: Agent runs then work tasks ──────────────────────────────────
    await db.execute(_del(AgentRun, AgentRun.user_id == user_id))
    await db.execute(_del(WorkTask, WorkTask.created_by_user_id == user_id))

    # ── Phase 3: Simple leaf-node owned records ──────────────────────────────
    await db.execute(_del(UserDepartmentAssignment, UserDepartmentAssignment.user_id == user_id))
    await db.execute(_del(UserPersonaPreference, UserPersonaPreference.user_id == user_id))

    # ── Phase 4: Shopify ─────────────────────────────────────────────────────
    shopify_ids = (await db.execute(
        select(ShopifyInstallation.id).where(ShopifyInstallation.user_id == user_id)
    )).scalars().all()
    if shopify_ids:
        await db.execute(_del(ShopifyIngestion, ShopifyIngestion.installation_id.in_(shopify_ids)))
    await db.execute(_del(ShopifyInstallation, ShopifyInstallation.user_id == user_id))

    # ── Phase 5: Alert definitions (cascade → alert_history) ─────────────────
    await db.execute(_del(AlertDefinition, AlertDefinition.user_id == user_id))

    # ── Phase 6: Dashboard chain ─────────────────────────────────────────────
    user_dcs_ids = (await db.execute(
        select(DashboardChatSession.id).where(DashboardChatSession.user_id == user_id)
    )).scalars().all()
    if user_dcs_ids:
        await db.execute(_del(DashboardChatMessage, DashboardChatMessage.session_id.in_(user_dcs_ids)))
    await db.execute(_del(DashboardChatSession, DashboardChatSession.user_id == user_id))

    dash_ids = (await db.execute(
        select(Dashboard.id).where(Dashboard.user_id == user_id)
    )).scalars().all()
    if dash_ids:
        await db.execute(_del(DashboardChatMessage, DashboardChatMessage.dashboard_id.in_(dash_ids)))
        await db.execute(_del(DashboardChatSession, DashboardChatSession.dashboard_id.in_(dash_ids)))
        await db.execute(_del(DashboardVersion, DashboardVersion.dashboard_id.in_(dash_ids)))
        await db.execute(_del(DashboardWidget, DashboardWidget.dashboard_id.in_(dash_ids)))
        await db.execute(_del(Dashboard, Dashboard.id.in_(dash_ids)))

    # ── Phase 7: Chat sessions ────────────────────────────────────────────────
    session_ids = (await db.execute(
        select(ChatSession.id).where(ChatSession.user_id == user_id)
    )).scalars().all()
    if session_ids:
        await db.execute(_del(ChatMessage, ChatMessage.session_id.in_(session_ids)))
    await db.execute(_del(ChatSession, ChatSession.user_id == user_id))

    # ── Phase 8: Charts ───────────────────────────────────────────────────────
    chart_ids = (await db.execute(
        select(Chart.id).where(Chart.user_id == user_id)
    )).scalars().all()
    if chart_ids:
        await db.execute(_null(DashboardWidget, DashboardWidget.chart_id.in_(chart_ids), chart_id=None))
        await db.execute(_null(ReportWidget, ReportWidget.chart_id.in_(chart_ids), chart_id=None))
        await db.execute(_del(ReportVersion, ReportVersion.chart_id.in_(chart_ids)))
    await db.execute(_del(Chart, Chart.user_id == user_id))

    # ── Phase 9: Reports ──────────────────────────────────────────────────────
    report_ids = (await db.execute(
        select(Report.id).where(Report.user_id == user_id)
    )).scalars().all()
    if report_ids:
        await db.execute(_del(ReportVersion, ReportVersion.report_id.in_(report_ids)))
        await db.execute(_del(ReportChatMessage, ReportChatMessage.report_id.in_(report_ids)))
        await db.execute(_del(ReportWidget, ReportWidget.report_id.in_(report_ids)))
    await db.execute(_del(ReportEmailSchedule, ReportEmailSchedule.user_id == user_id))
    await db.execute(_del(Report, Report.user_id == user_id))

    # ── Phase 10: Feedback ────────────────────────────────────────────────────
    await db.execute(_del(Feedback, Feedback.user_id == user_id))

    # ── Phase 11: Connections (DB CASCADE handles file/table data) ────────────
    await db.execute(_del(TableInfo, TableInfo.user_id == user_id))
    await db.execute(_del(ConnectionTablePreference, ConnectionTablePreference.user_id == user_id))

    # Null out widget refs to charts belonging to this user's connections.
    # The DB may CASCADE-delete those charts when connections are dropped,
    # so widget references must be cleared first to avoid FK violations.
    conn_ids = (await db.execute(
        select(Connection.id).where(Connection.user_id == user_id)
    )).scalars().all()
    if conn_ids:
        conn_chart_ids = (await db.execute(
            select(Chart.id).where(Chart.connection_id.in_(conn_ids))
        )).scalars().all()
        if conn_chart_ids:
            await db.execute(_null(DashboardWidget, DashboardWidget.chart_id.in_(conn_chart_ids), chart_id=None))
            await db.execute(_null(ReportWidget, ReportWidget.chart_id.in_(conn_chart_ids), chart_id=None))
            await db.execute(_del(ReportVersion, ReportVersion.chart_id.in_(conn_chart_ids)))

    # Also clear chat messages/sessions on this user's connections owned by others.
    # connection deletion cascades to chat_sessions; chat_messages FK blocks that.
    if conn_ids:
        conn_session_ids = (await db.execute(
            select(ChatSession.id).where(ChatSession.connection_id.in_(conn_ids))
        )).scalars().all()
        if conn_session_ids:
            await db.execute(_del(ChatMessage, ChatMessage.session_id.in_(conn_session_ids)))
        await db.execute(_del(ChatSession, ChatSession.connection_id.in_(conn_ids)))

    await db.execute(_del(Connection, Connection.user_id == user_id))

    # ── Phase 12: Delete the user (pinned_* auto-cascade) ────────────────────
    await db.execute(_del(User, User.id == user_id))


async def main(dry_run: bool, confirmed: bool = False) -> None:
    db_url = f"mysql+aiomysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    engine = create_async_engine(db_url, pool_pre_ping=True, echo=False)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with Session() as db:
        result = await db.execute(select(User).order_by(User.company_id, User.id))
        all_users = result.scalars().all()

    keep_lower = {e.lower() for e in KEEP_EMAILS}

    to_keep = [u for u in all_users if u.email and u.email.lower() in keep_lower]
    to_delete = [u for u in all_users if not (u.email and u.email.lower() in keep_lower)]

    print(f"\n{'=' * 60}")
    print(f"  Total users in DB : {len(all_users)}")
    print(f"  Keeping           : {len(to_keep)}")
    print(f"  {'DRY-RUN — would delete' if dry_run else 'Deleting'}  : {len(to_delete)}")
    print(f"{'=' * 60}")

    if to_keep:
        print("\nKEEPING:")
        for u in to_keep:
            print(f"  [{u.id:>4}]  {u.email:<40}  company={u.company_id}  active={u.is_active}")

    if to_delete:
        print("\nTO DELETE:")
        for u in to_delete:
            print(f"  [{u.id:>4}]  {u.email or '(no email)':<40}  username={u.username}  company={u.company_id}")

    # Warn about keep-list emails that don't exist in the DB
    found_emails = {u.email.lower() for u in all_users if u.email}
    missing = keep_lower - found_emails
    if missing:
        print(f"\nWARNING — these keep-list emails were NOT found in DB:")
        for e in sorted(missing):
            print(f"  {e}")

    if not to_delete:
        print("\nNothing to delete.")
        await engine.dispose()
        return

    if dry_run:
        print("\n[DRY RUN] No changes made.")
        await engine.dispose()
        return

    if not confirmed:
        confirm = input(f"\nType YES to permanently delete {len(to_delete)} user(s) and all their data: ").strip()
        if confirm != "YES":
            print("Aborted.")
            await engine.dispose()
            return

    async with Session() as db:
        failed = []
        for u in to_delete:
            try:
                await _purge_user_data(db, u.id)
                await db.commit()
                print(f"  Deleted [{u.id}] {u.email or u.username}")
            except Exception as exc:
                await db.rollback()
                failed.append((u, exc))
                print(f"  ERROR deleting [{u.id}] {u.email or u.username}: {exc}")

    if failed:
        print(f"\n{len(failed)} deletion(s) failed:")
        for u, exc in failed:
            print(f"  [{u.id}] {u.email}: {exc}")
    else:
        print(f"\nDone. {len(to_delete)} user(s) permanently deleted.")

    await engine.dispose()


if __name__ == "__main__":
    dry_run = "--dry-run" in sys.argv
    confirmed = "--confirm" in sys.argv
    asyncio.run(main(dry_run, confirmed))
