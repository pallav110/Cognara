"""
SQLAlchemy ORM Models

Consolidated models file for the application.
"""
from datetime import datetime, timezone
import json
from typing import List, Dict, Optional, Union

from sqlalchemy import (
    Column, Integer, BigInteger, String, ForeignKey, UniqueConstraint, Index,
    Text, Float, DateTime, JSON
)
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship
from sqlalchemy.dialects.mysql import LONGTEXT

from config.database import Base
from config.settings import RefreshFrequency


# =============================================================================
# Helpers
# =============================================================================
def utcnow() -> datetime:
    """Return current UTC time as timezone-aware datetime."""
    return datetime.now(timezone.utc)


# All valid sidebar section keys
SIDEBAR_SECTIONS = [
    "chat", "members", "dashboards", "user_dashboards",
    "shared_with_me", "reports", "user_reports", "admin_playground",
    "document_intelligence",
]

# Sections excluded from the backward-compat "NULL = all" default for non-admin users.
# These require an explicit grant by a superadmin or admin.
RESTRICTED_SIDEBAR_SECTIONS = {"admin_playground", "document_intelligence"}


# =============================================================================
# Industry  (top of the context hierarchy)
# =============================================================================

class Industry(Base):
    """
    Top-level industry grouping (e.g. Retail, Healthcare, Finance).
    Companies belong to an industry; industry-level context is injected into
    every AI prompt for any company in that industry.
    """
    __tablename__ = "industries"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(50), unique=True, index=True, nullable=False)   # e.g. "retail"
    name = Column(String(255), nullable=False)                           # e.g. "Retail & E-commerce"
    description = Column(Text, nullable=True)
    is_active = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    contexts = relationship(
        "IndustryContext",
        back_populates="industry",
        cascade="all, delete-orphan",
    )


class IndustryContext(Base):
    """
    Industry-level knowledge entries used to prime AI prompts for every company
    in this industry.  Managed by superadmins only.

    Examples:
      - "Retail industry standard: revenue is net of returns."
      - "Healthcare: always filter active patients unless stated otherwise."
    """
    __tablename__ = "industry_contexts"

    id = Column(Integer, primary_key=True, index=True)
    industry_id = Column(
        Integer,
        ForeignKey("industries.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    context_type = Column(
        String(32),
        nullable=False,
        default="general",
        index=True,
    )  # "general" | "technical" | "sql_pattern"
    content = Column(Text, nullable=False)
    is_active = Column(Integer, default=1, nullable=False)
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    industry = relationship("Industry", back_populates="contexts")


# =============================================================================
# Auth, Companies & Users
# =============================================================================

class Role(Base):
    __tablename__ = "roles"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(50), index=True, nullable=False)
    company_code = Column(String(50), nullable=True, index=True)  # references companies.code
    is_system = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint('company_code', 'name', name='_company_role_uc'),)


class Company(Base):
    """
    Logical company/tenant grouping.

    Users are associated to a company via the existing `User.company_id` field,
    which stores the `code` for backward compatibility.
    """
    __tablename__ = "companies"
    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(50), unique=True, index=True, nullable=False)
    name = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=utcnow)


class CompanyConfig(Base):
    """
    Per-company configuration (single row per company_code).
    Stores public URLs for uploaded assets under /uploads/companies/<company_code>/...
    """
    __tablename__ = "company_configs"
    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), unique=True, index=True, nullable=False)

    # Industry linkage — references industries.code (soft reference, no FK constraint
    # so existing rows with industry_name strings don't break on migration)
    industry_code = Column(String(50), nullable=True, index=True)
    industry_name = Column(String(255), nullable=True)  # legacy free-text; kept for display

    title = Column(String(255), nullable=True)
    prompt = Column(Text, nullable=True)
    general_prompt = Column(Text, nullable=True)
    technical_prompt = Column(Text, nullable=True)
    website = Column(String(500), nullable=True)
    address = Column(String(500), nullable=True)

    logo_url = Column(String(500), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    og_image_url = Column(String(500), nullable=True)
    favicon_url = Column(String(500), nullable=True)

    # Generic configuration document (e.g. PDF/DOC/XLS) stored in S3
    config_file_url = Column(String(500), nullable=True)
    config_file_context = Column(Text, nullable=True)
    config_file_context_status = Column(String(32), default="none", nullable=True)
    config_file_context_error = Column(Text, nullable=True)
    config_file_context_updated_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class CompanyConfigDocument(Base):
    """
    Per-company uploaded document entries.
    Enables multi-file upload + file-level status tracking.
    """
    __tablename__ = "company_config_documents"
    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), index=True, nullable=False)
    file_name = Column(String(255), nullable=False)
    file_url = Column(String(500), nullable=False)
    file_key = Column(String(700), nullable=False)
    context = Column(Text, nullable=True)
    context_status = Column(String(32), default="none", nullable=True)
    context_error = Column(Text, nullable=True)
    context_updated_at = Column(DateTime, nullable=True)
    readable_summary = Column(Text, nullable=True)
    readable_summary_status = Column(String(32), default="none", nullable=True)
    readable_summary_error = Column(Text, nullable=True)
    readable_summary_updated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class CompanyReadableSummary(Base):
    """
    Per-company aggregated natural-language summary of every uploaded document.
    Rebuilt by the summarization worker whenever a document is added, replaced,
    or removed. The export endpoint serves this row directly.
    """
    __tablename__ = "company_readable_summary"
    company_code = Column(String(50), primary_key=True, index=True)
    markdown = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class FeedbackConnectionSummary(Base):
    """
    Per-connection aggregate of all live admin-approved feedback rules.

    Rebuilt after accept / decline / supersede. feedback_node reads this row
    alongside top-k semantic neighbors so long-tail rules are not lost.
    """
    __tablename__ = "feedback_connection_summary"
    company_code = Column(String(50), primary_key=True, index=True)
    connection_id = Column(
        Integer,
        ForeignKey("connections.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    summary_text = Column(Text, nullable=True)
    feedback_ids = Column(JSON, nullable=True)
    feedback_count = Column(Integer, default=0, nullable=False)
    status = Column(String(32), default="none", nullable=False)
    error = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class OrganizationOnboardingProfile(Base):
    """
    Additive onboarding state for a company.

    Keeps onboarding-specific data out of legacy company/company_config rows
    so deployment can stay additive.
    """
    __tablename__ = "organization_onboarding_profiles"

    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), unique=True, index=True, nullable=False)
    subdomain = Column(String(100), unique=True, index=True, nullable=True)
    staging_workspace_domain = Column(String(255), unique=True, index=True, nullable=True)
    production_workspace_domain = Column(String(255), unique=True, index=True, nullable=True)
    organization_description = Column(Text, nullable=True)
    subscription_tier_key = Column(String(50), nullable=False, default="starter")
    onboarding_status = Column(String(32), nullable=False, default="completed")
    has_onboarded = Column(Integer, nullable=False, default=0)
    primary_admin_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    primary_admin_email = Column(String(255), nullable=True)
    welcome_email_sent_at = Column(DateTime, nullable=True)
    welcome_email_status = Column(String(32), nullable=True)
    welcome_email_error = Column(Text, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(100), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=False)
    user_id = Column(String(50), unique=True, index=True, nullable=True)
    name = Column(String(255), nullable=True)
    email = Column(String(255), unique=True, index=True, nullable=True)
    phone_number = Column(String(20), nullable=True)
    company_id = Column(String(50), nullable=True)
    user_type = Column(Integer, default=0, nullable=True)
    is_active = Column(Integer, default=1, nullable=True)
    avatar = Column(String(500), nullable=True)  # Store avatar file path or URL
    dashboard_refresh_frequency = Column(String(50), default="manual", nullable=True)
    notification_email = Column(String(255), nullable=True)
    roles = Column(String(1000), default='["viewer"]', nullable=True)  # JSON array of role strings
    sidebar_permissions = Column(String(2000), default=None, nullable=True)  # JSON array of allowed sidebar keys
    can_give_feedback = Column(Integer, default=1, nullable=False)  # 1 = allowed, 0 = blocked
    token_version = Column(Integer, default=0, nullable=False)  # bumped to invalidate all JWTs
    created_at = Column(DateTime, default=utcnow, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=True)
    
    connections = relationship("Connection", back_populates="owner", cascade="all, delete-orphan")
    auth_sessions = relationship("AuthSession", back_populates="user", cascade="all, delete-orphan")

    def get_roles(self) -> List[str]:
        """Parse and return list of roles. Index 0 is primary role."""
        if not self.roles:
            return []
        try:
            return json.loads(self.roles)
        except json.JSONDecodeError:
            return []
    
    def set_roles(self, role_list: List[str]) -> None:
        """Store roles as JSON array."""
        self.roles = json.dumps(role_list) if role_list else '[]'
    
    def is_admin(self) -> bool:
        """Check if user has admin-level role (admin or superadmin)."""
        roles = self.get_roles()
        return 'admin' in roles or 'superadmin' in roles

    def is_superadmin(self) -> bool:
        """Check if user has superadmin role (global, cross-company)."""
        return 'superadmin' in self.get_roles()

    def has_playground_access(self) -> bool:
        """Check if user can access admin playground (admin/superadmin or explicitly granted)."""
        if self.is_admin():
            return True
        if not self.sidebar_permissions:
            return False
        try:
            return "admin_playground" in json.loads(self.sidebar_permissions)
        except json.JSONDecodeError:
            return False

    def has_document_intelligence_access(self) -> bool:
        """Document Intelligence API (admin/superadmin or explicit sidebar grant)."""
        if self.is_admin() or self.is_superadmin():
            return True
        if not self.sidebar_permissions:
            return False
        try:
            return "document_intelligence" in json.loads(self.sidebar_permissions)
        except json.JSONDecodeError:
            return False

    def get_sidebar_permissions(self) -> List[str]:
        """Parse and return list of allowed sidebar section keys.

        Permission hierarchy:
        - Superadmin: always gets all sections (unrestricted).
        - Admin: NULL → all sections (backward compat, including restricted ones).
        - Viewer/RBAC user: NULL → all non-restricted sections (backward compat).
          Restricted sections (e.g. admin_playground) require an explicit grant.
        - Any role with explicit sidebar_permissions: returns only what's stored.
        """
        if self.is_superadmin():
            return list(SIDEBAR_SECTIONS)
        if not self.sidebar_permissions:
            if self.is_admin():
                return list(SIDEBAR_SECTIONS)
            return [s for s in SIDEBAR_SECTIONS if s not in RESTRICTED_SIDEBAR_SECTIONS]
        try:
            perms = json.loads(self.sidebar_permissions)
            return [p for p in perms if p in SIDEBAR_SECTIONS]
        except json.JSONDecodeError:
            if self.is_admin():
                return list(SIDEBAR_SECTIONS)
            return [s for s in SIDEBAR_SECTIONS if s not in RESTRICTED_SIDEBAR_SECTIONS]
    
    def set_sidebar_permissions(self, sections: List[str]) -> None:
        """Validate and store sidebar permissions as JSON array."""
        valid = [s for s in sections if s in SIDEBAR_SECTIONS]
        self.sidebar_permissions = json.dumps(valid) if valid else json.dumps([])
    
    def get_notification_emails(self) -> List[str]:
        """
        Parse notification email field and return list of emails.
        Handles both old format (single string) and new format (JSON array).
        Returns user's account email as fallback if no notification email is set.
        """
        if not self.notification_email:
            # Fallback to account email if no notification email set
            return [self.email] if self.email else []
        
        email_str = self.notification_email.strip()
        
        # Check if it's JSON array format
        if email_str.startswith('['):
            try:
                emails = json.loads(email_str)
                # Validate and filter valid emails
                return [e.strip() for e in emails if e and '@' in e]
            except json.JSONDecodeError:
                pass
        
        # Legacy format: single email string
        if '@' in email_str:
            return [email_str]
        
        # Invalid or empty, fallback to account email
        return [self.email] if self.email else []
    
    def set_notification_emails(self, emails: List[str]) -> None:
        """
        Store list of emails as JSON array in the notificationemail column.
        Validates, cleans, and deduplicates emails.
        Stores as plain string if only 1 email (backward compatibility).
        Stores as JSON array if multiple emails.
        """
        if not emails:
            self.notification_email = None
            return
        
        # Clean, validate, and deduplicate
        valid_emails = []
        seen = set()
        
        for email in emails:
            email = email.strip().lower()
            # Basic email validation: must have @ and . after @
            if email and '@' in email and '.' in email.split('@')[1]:
                if email not in seen:
                    valid_emails.append(email)
                    seen.add(email)
        
        if not valid_emails:
            self.notification_email = None
        elif len(valid_emails) == 1:
            # Store as plain string for backward compatibility
            self.notification_email = valid_emails[0]
        else:
            # Store as JSON array for multiple emails
            self.notification_email = json.dumps(valid_emails)


# =============================================================================
# Persona Development
# =============================================================================
class UserDepartmentAssignment(Base):
    __tablename__ = "user_department_assignments"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    department_id = Column(Integer, ForeignKey("work_departments.id"), nullable=False, index=True)
    assigned_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class WorkCategory(Base):
    __tablename__ = "work_categories"

    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    code = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    general_prompt = Column(Text, nullable=True)
    technical_prompt = Column(Text, nullable=True)
    is_active = Column(Integer, default=1, nullable=False)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    departments = relationship("WorkDepartment", back_populates="category")
    documents = relationship(
        "WorkCategoryDocument",
        back_populates="category",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint("company_code", "code", name="_company_work_category_code_uc"),
    )


class WorkCategoryDocument(Base):
    __tablename__ = "work_category_documents"

    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    category_id = Column(
        Integer,
        ForeignKey("work_categories.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    file_name = Column(String(255), nullable=False)
    file_url = Column(String(500), nullable=False)
    file_key = Column(String(700), nullable=False)
    context = Column(Text, nullable=True)
    context_status = Column(String(32), default="none", nullable=True)
    context_error = Column(Text, nullable=True)
    context_updated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    category = relationship("WorkCategory", back_populates="documents")


class WorkDepartment(Base):
    __tablename__ = "work_departments"

    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    category_id = Column(Integer, ForeignKey("work_categories.id"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    code = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    is_active = Column(Integer, default=1, nullable=False)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    category = relationship("WorkCategory", back_populates="departments")
    member_assignments = relationship("UserDepartmentAssignment", backref="department")

    __table_args__ = (
        UniqueConstraint("company_code", "code", name="_company_work_department_code_uc"),
    )


class PersonaVersion(Base):
    __tablename__ = "persona_versions"

    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    scope_type = Column(String(20), nullable=False, index=True)  # category | department
    category_id = Column(Integer, ForeignKey("work_categories.id"), nullable=True, index=True)
    department_id = Column(Integer, ForeignKey("work_departments.id"), nullable=True, index=True)
    version_number = Column(Integer, nullable=False)
    version_label = Column(String(100), nullable=True)
    status = Column(String(20), default="draft", nullable=False)
    is_active = Column(Integer, default=0, nullable=False)
    summary = Column(Text, nullable=True)
    behavior_json = Column(Text, nullable=True, default="{}")
    tool_policy_json = Column(Text, nullable=True, default="{}")
    approval_policy_json = Column(Text, nullable=True, default="{}")
    memory_policy_json = Column(Text, nullable=True, default="{}")
    change_note = Column(Text, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    activated_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("category_id", "version_number", name="_category_persona_version_uc"),
        UniqueConstraint("department_id", "version_number", name="_department_persona_version_uc"),
    )


class UserPersonaPreference(Base):
    __tablename__ = "user_persona_preferences"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    preferred_department_id = Column(Integer, ForeignKey("work_departments.id"), nullable=True, index=True)
    preferred_tone = Column(String(100), nullable=True)
    approval_strictness = Column(String(50), nullable=True)
    output_format = Column(String(100), nullable=True)
    communication_style = Column(String(100), nullable=True)
    general_prompt = Column(Text, nullable=True)
    technical_prompt = Column(Text, nullable=True)
    preferences_json = Column(Text, nullable=True, default="{}")
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class GlobalRuntimeSetting(Base):
    __tablename__ = "global_runtime_settings"

    id = Column(Integer, primary_key=True, index=True)
    setting_key = Column(String(128), unique=True, index=True, nullable=False)
    encrypted_value = Column(Text, nullable=False)
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    updater = relationship("User")


# =============================================================================
# Connections & Data Sources
# =============================================================================
class Connection(Base):
    __tablename__ = "connections"
    id = Column(Integer, primary_key=True, index=True)
    type = Column(String(50), nullable=False)
    connection_name = Column(String(255), index=True, nullable=False)
    host = Column(String(255), nullable=False)
    port = Column(Integer, nullable=False)
    database = Column(String(255), nullable=False)
    username = Column(String(255), nullable=False)
    encrypted_password = Column(String(512), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    # Denormalised company scope — mirrors owner.company_id so connections can be
    # queried directly by company without joining through users.
    company_code = Column(String(50), nullable=True, index=True)
    visibility = Column(String(20), default='personal', nullable=False)
    isConnected = Column(Integer, default=0, nullable=False)
    schema_name = Column(String(255), nullable=True)  # For Postgres schema-specific connections (e.g., Shopify)
    ssl_mode = Column(String(50), nullable=True, default="prefer")
    is_read_only = Column(Integer, nullable=True, default=1)
    statement_timeout_ms = Column(Integer, nullable=True, default=30000)
    refresh_frequency = Column(String(50), default=RefreshFrequency.MANUAL.value)
    last_refreshed_at = Column(DateTime, nullable=True)
    next_refresh_at = Column(DateTime, nullable=True)
    # Durable chart-refresh circuit breaker / source health (DB authoritative).
    health_status = Column(String(32), default="unknown", nullable=False)
    consecutive_refresh_failures = Column(Integer, default=0, nullable=False)
    next_refresh_retry_at = Column(DateTime, nullable=True)
    refresh_paused_reason_code = Column(String(64), nullable=True)
    refresh_paused_reason_safe = Column(String(255), nullable=True)
    refresh_auto_paused_at = Column(DateTime, nullable=True)
    refresh_manual_paused_at = Column(DateTime, nullable=True)
    last_health_checked_at = Column(DateTime, nullable=True)
    last_health_success_at = Column(DateTime, nullable=True)
    health_version = Column(Integer, default=0, nullable=False)
    role_permissions = Column(String(2000), default='[]', nullable=True)  # JSON array of role names
    user_permissions = Column(Text, nullable=True)
    is_deleted = Column(Integer, default=0, nullable=False)  # Soft-delete flag (1 = deleted)
    owner = relationship("User", back_populates="connections")

    def get_role_permissions(self) -> List[str]:
        """Get roles that have explicit access to this connection."""
        if not self.role_permissions:
            return []
        try:
            return json.loads(self.role_permissions)
        except json.JSONDecodeError:
            return []
    
    def set_role_permissions(self, roles: List[str]) -> None:
        """Store role permissions as JSON array."""
        self.role_permissions = json.dumps(roles) if roles else '[]'

    def get_user_permissions(self) -> Dict[int, str]:
        """Parse and return user_id->permission mapping."""
        if not self.user_permissions:
            return {}
        try:
            return {int(k): v for k, v in json.loads(self.user_permissions).items()}
        except (json.JSONDecodeError, ValueError):
            return {}

    def set_user_permissions(self, permissions: Dict[int, str]) -> None:
        """Store user-specific permissions as JSON."""
        self.user_permissions = (
            json.dumps({str(k): v for k, v in permissions.items()}) if permissions else '{}'
        )

    def is_company_shared(self) -> bool:
        return (getattr(self, "visibility", None) or "personal") == "company_shared"

    # Charts are NOT cascade-deleted on soft-delete; they are frozen instead.
    charts = relationship("Chart", back_populates="connection")
    table_infos = relationship("TableInfo", back_populates="connection", cascade="all, delete-orphan")
    chat_sessions = relationship("ChatSession", back_populates="connection", cascade="all, delete-orphan")
    chat_messages = relationship("ChatMessage", back_populates="connection", cascade="all, delete-orphan")

    __table_args__ = (UniqueConstraint('user_id', 'connection_name', name='_user_connection_uc'),)


class ConnectionGroup(Base):
    """Named set of connections with relatedness gate + join graph."""

    __tablename__ = "connection_groups"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    company_code = Column(String(50), nullable=True, index=True)
    # draft|pending_relatedness|pending_confirm|pending_metakb|active|rejected
    status = Column(String(32), nullable=False, default="draft", index=True)
    pre_score = Column(Float, nullable=True)
    relatedness_score = Column(Float, nullable=True)
    last_report_json = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    owner = relationship("User")
    members = relationship(
        "ConnectionGroupMember",
        back_populates="group",
        cascade="all, delete-orphan",
    )
    join_edges = relationship(
        "ConnectionGroupJoinEdge",
        back_populates="group",
        cascade="all, delete-orphan",
    )


class ConnectionGroupMember(Base):
    __tablename__ = "connection_group_members"

    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("connection_groups.id", ondelete="CASCADE"), nullable=False)
    connection_id = Column(
        Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role = Column(String(32), nullable=False, default="secondary")  # primary|secondary
    # pending|active|rejected|pending_metakb
    member_status = Column(String(32), nullable=False, default="pending")
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    group = relationship("ConnectionGroup", back_populates="members")
    connection = relationship("Connection")

    __table_args__ = (
        UniqueConstraint("group_id", "connection_id", name="uq_connection_group_member"),
    )


class ConnectionGroupJoinEdge(Base):
    __tablename__ = "connection_group_join_edges"

    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(
        Integer, ForeignKey("connection_groups.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_connection_id = Column(
        Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False
    )
    from_table = Column(String(254), nullable=False)
    from_field = Column(String(254), nullable=False)
    to_connection_id = Column(
        Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False
    )
    to_table = Column(String(254), nullable=False)
    to_field = Column(String(254), nullable=False)
    direction = Column(String(32), nullable=False, default="A_refers_to_B")
    confidence = Column(Float, nullable=False, default=0.0)
    method = Column(String(32), nullable=False, default="auto")  # auto|manual
    # proposed|auto_approved|user_confirmed|rejected|stale
    status = Column(String(32), nullable=False, default="proposed")
    evidence_json = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    group = relationship("ConnectionGroup", back_populates="join_edges")

    __table_args__ = (
        Index("ix_connection_group_join_edges_status", "group_id", "status"),
    )


class TableInfo(Base):
    __tablename__ = "table_info"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True) 
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    database_name = Column(String(255), nullable=False)
    table_name = Column(String(255), nullable=False)
    schema_info = Column(Text, nullable=False)
    description = Column(String(1000), nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    owner = relationship("User")
    connection = relationship("Connection", back_populates="table_infos")


class ConnectionTablePreference(Base):
    """
    Stores proactive table recommendations and final user selections per connection.
    """
    __tablename__ = "connection_table_preferences"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    company_code = Column(String(50), nullable=True, index=True)
    database_name = Column(String(255), nullable=True)
    schema_name = Column(String(255), nullable=True)
    table_name = Column(String(255), nullable=False)
    table_comment = Column(String(1000), nullable=True)
    table_desc = Column(Text, nullable=True)
    columns_json = Column(Text, nullable=True, default="{}")
    joins_json = Column(Text, nullable=True, default="[]")
    is_available = Column(Integer, default=1, nullable=False)
    is_recommended = Column(Integer, default=0, nullable=False)
    is_selected = Column(Integer, default=0, nullable=False)
    selection_source = Column(String(32), default="system", nullable=False)
    relevance_score = Column(Integer, default=0, nullable=False)
    recommendation_reason = Column(String(1000), nullable=True)
    matched_terms_json = Column(Text, nullable=True, default="[]")
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "connection_id", "table_name", name="_user_connection_table_pref_uc"),
    )


class FileAsset(Base):
    __tablename__ = "file_assets"

    id = Column(Integer, primary_key=True, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    source_kind = Column(String(32), nullable=False)
    source_locator = Column(String(1000), nullable=False)
    source_name = Column(String(255), nullable=True)
    file_format = Column(String(16), nullable=False)
    content_type = Column(String(255), nullable=True)
    size_bytes = Column(Integer, nullable=True)
    fingerprint = Column(String(128), nullable=True)
    parser_version = Column(String(64), nullable=True)
    asset_status = Column(String(32), nullable=False, default="active")
    schema_version_hash = Column(String(128), nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    last_parsed_at = Column(DateTime, nullable=True)
    last_refresh_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class FileParseJob(Base):
    __tablename__ = "file_parse_jobs"

    id = Column(Integer, primary_key=True, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    file_asset_id = Column(Integer, ForeignKey("file_assets.id", ondelete="CASCADE"), nullable=False, index=True)
    triggered_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    parse_mode = Column(String(32), nullable=False)
    trigger_kind = Column(String(32), nullable=False, default="manual")
    status = Column(String(32), nullable=False, default="pending", index=True)
    attempt_number = Column(Integer, nullable=False, default=1)
    parser_version = Column(String(64), nullable=False)
    confidence_score = Column(Float, nullable=True)
    requires_review = Column(Integer, nullable=False, default=0)
    error_code = Column(String(64), nullable=True)
    error_summary = Column(Text, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class FileSheetSnapshot(Base):
    __tablename__ = "file_sheet_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    parse_job_id = Column(Integer, ForeignKey("file_parse_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    file_asset_id = Column(Integer, ForeignKey("file_assets.id", ondelete="CASCADE"), nullable=False, index=True)
    sheet_name = Column(String(255), nullable=False)
    sheet_index = Column(Integer, nullable=False, default=0)
    used_range_json = Column(Text, nullable=True)
    row_count = Column(Integer, nullable=False, default=0)
    column_count = Column(Integer, nullable=False, default=0)
    detected_table_count = Column(Integer, nullable=False, default=0)
    confidence_score = Column(Float, nullable=True)
    status = Column(String(32), nullable=False, default="ready")
    summary = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class FileDetectedTable(Base):
    __tablename__ = "file_detected_tables"

    id = Column(Integer, primary_key=True, index=True)
    parse_job_id = Column(Integer, ForeignKey("file_parse_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    file_asset_id = Column(Integer, ForeignKey("file_assets.id", ondelete="CASCADE"), nullable=False, index=True)
    sheet_snapshot_id = Column(Integer, ForeignKey("file_sheet_snapshots.id", ondelete="CASCADE"), nullable=False, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    table_key = Column(String(255), nullable=False)
    table_name = Column(String(255), nullable=False)
    table_index = Column(Integer, nullable=False, default=0)
    header_row_index = Column(Integer, nullable=True)
    start_row = Column(Integer, nullable=False, default=1)
    end_row = Column(Integer, nullable=False, default=1)
    start_col = Column(Integer, nullable=False, default=1)
    end_col = Column(Integer, nullable=False, default=1)
    row_count = Column(Integer, nullable=False, default=0)
    column_count = Column(Integer, nullable=False, default=0)
    confidence_score = Column(Float, nullable=True)
    schema_hash = Column(String(128), nullable=True)
    warning_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class FileDetectedColumn(Base):
    __tablename__ = "file_detected_columns"

    id = Column(Integer, primary_key=True, index=True)
    detected_table_id = Column(Integer, ForeignKey("file_detected_tables.id", ondelete="CASCADE"), nullable=False, index=True)
    ordinal_position = Column(Integer, nullable=False)
    column_name = Column(String(255), nullable=False)
    source_header_value = Column(String(255), nullable=True)
    inferred_type = Column(String(64), nullable=False, default="TEXT")
    is_nullable = Column(Integer, nullable=False, default=1)
    sample_values_json = Column(Text, nullable=True)
    confidence_score = Column(Float, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class FileParseWarning(Base):
    __tablename__ = "file_parse_warnings"

    id = Column(Integer, primary_key=True, index=True)
    parse_job_id = Column(Integer, ForeignKey("file_parse_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    sheet_snapshot_id = Column(Integer, ForeignKey("file_sheet_snapshots.id", ondelete="CASCADE"), nullable=True, index=True)
    detected_table_id = Column(Integer, ForeignKey("file_detected_tables.id", ondelete="CASCADE"), nullable=True, index=True)
    warning_code = Column(String(64), nullable=False)
    severity = Column(String(16), nullable=False, default="warning")
    message = Column(Text, nullable=False)
    context_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class FileRefreshRun(Base):
    __tablename__ = "file_refresh_runs"

    id = Column(Integer, primary_key=True, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    file_asset_id = Column(Integer, ForeignKey("file_assets.id", ondelete="CASCADE"), nullable=False, index=True)
    triggered_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    trigger_kind = Column(String(32), nullable=False, default="manual")
    status = Column(String(32), nullable=False, default="pending", index=True)
    parser_version = Column(String(64), nullable=True)
    schema_changed = Column(Integer, nullable=False, default=0)
    stale_reason = Column(String(64), nullable=True)
    error_summary = Column(Text, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class FileQueryAudit(Base):
    __tablename__ = "file_query_audits"

    id = Column(Integer, primary_key=True, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    file_asset_id = Column(Integer, ForeignKey("file_assets.id", ondelete="SET NULL"), nullable=True, index=True)
    parse_job_id = Column(Integer, ForeignKey("file_parse_jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    executed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    query_text = Column(Text, nullable=False)
    normalized_query = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending", index=True)
    row_count = Column(Integer, nullable=False, default=0)
    result_truncated = Column(Integer, nullable=False, default=0)
    duration_ms = Column(Integer, nullable=True)
    timeout_ms = Column(Integer, nullable=True)
    memory_limit_mb = Column(Integer, nullable=True)
    detected_tables_json = Column(Text, nullable=True)
    error_summary = Column(Text, nullable=True)
    executed_at = Column(DateTime, nullable=False, default=utcnow)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class WorkTask(Base):
    """
    Generic task entity for scalable orchestration across product surfaces.
    """
    __tablename__ = "work_tasks"

    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    task_type = Column(String(100), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="queued", index=True)
    priority = Column(String(32), nullable=False, default="medium", index=True)
    approval_state = Column(String(32), nullable=False, default="not_required", index=True)
    category_id = Column(Integer, ForeignKey("work_categories.id"), nullable=True, index=True)
    department_id = Column(Integer, ForeignKey("work_departments.id"), nullable=True, index=True)
    assignee_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    source_type = Column(String(100), nullable=True, index=True)
    source_id = Column(String(100), nullable=True, index=True)
    context_json = Column(Text, nullable=True, default="{}")
    task_metadata_json = Column("metadata_json", Text, nullable=True, default="{}")
    result_json = Column(Text, nullable=True, default="{}")
    tags_json = Column(Text, nullable=True, default="[]")
    due_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    activities = relationship("TaskActivity", back_populates="task", cascade="all, delete-orphan")


class TaskActivity(Base):
    """
    Immutable task event log for auditability and future orchestration use cases.
    """
    __tablename__ = "task_activities"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("work_tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    event_type = Column(String(50), nullable=False, index=True)
    note = Column(Text, nullable=True)
    payload_json = Column(Text, nullable=True, default="{}")
    created_at = Column(DateTime, default=utcnow, nullable=False)

    task = relationship("WorkTask", back_populates="activities")


# =============================================================================
# Agent Pipeline
# =============================================================================
class AgentRun(Base):
    __tablename__ = "agent_runs"

    id = Column(Integer, primary_key=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="SET NULL"), nullable=True, index=True)
    surface_type = Column(String(50), nullable=False, default="chat", index=True)
    pipeline_key = Column(String(100), nullable=False, default="default", index=True)
    status = Column(String(32), nullable=False, default="queued", index=True)
    current_stage = Column(String(50), nullable=True, index=True)
    priority = Column(String(32), nullable=False, default="medium", index=True)
    source_type = Column(String(100), nullable=True, index=True)
    source_id = Column(String(100), nullable=True, index=True)
    prompt = Column(Text, nullable=True)
    input_json = Column(Text, nullable=True, default="{}")
    context_json = Column(Text, nullable=True, default="{}")
    output_json = Column(Text, nullable=True, default="{}")
    error_json = Column(Text, nullable=True, default="{}")
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    owner = relationship("User")
    connection = relationship("Connection")
    steps = relationship("AgentStep", back_populates="run", cascade="all, delete-orphan")
    events = relationship("AgentEvent", back_populates="run", cascade="all, delete-orphan")


class AgentStep(Base):
    __tablename__ = "agent_steps"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(Integer, ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    step_key = Column(String(100), nullable=False)
    stage_key = Column(String(50), nullable=False, index=True)
    queue_name = Column(String(100), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="queued", index=True)
    step_order = Column(Integer, nullable=False, default=1)
    attempt_count = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    blocking_task_id = Column(Integer, ForeignKey("work_tasks.id"), nullable=True, index=True)
    input_json = Column(Text, nullable=True, default="{}")
    result_json = Column(Text, nullable=True, default="{}")
    error_json = Column(Text, nullable=True, default="{}")
    scheduled_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    run = relationship("AgentRun", back_populates="steps")
    blocking_task = relationship("WorkTask")
    events = relationship("AgentEvent", back_populates="step", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("run_id", "step_key", name="_agent_run_step_key_uc"),
        UniqueConstraint("run_id", "step_order", name="_agent_run_step_order_uc"),
    )


class AgentEvent(Base):
    __tablename__ = "agent_events"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(Integer, ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    step_id = Column(Integer, ForeignKey("agent_steps.id", ondelete="CASCADE"), nullable=True, index=True)
    company_code = Column(String(50), nullable=False, index=True)
    actor_type = Column(String(32), nullable=False, default="system", index=True)
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    event_type = Column(String(64), nullable=False, index=True)
    message = Column(Text, nullable=True)
    payload_json = Column(Text, nullable=True, default="{}")
    created_at = Column(DateTime, default=utcnow, nullable=False)

    run = relationship("AgentRun", back_populates="events")
    step = relationship("AgentStep", back_populates="events")
    actor = relationship("User")


# =============================================================================
# Request Lifecycle Logging
# =============================================================================

class RequestLifecycleLog(Base):
    """Top-level record for a single HTTP request lifecycle."""
    __tablename__ = "request_lifecycle_logs"

    id = Column(Integer, primary_key=True, index=True)
    request_id = Column(String(36), unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    endpoint = Column(String(255), nullable=False, index=True)
    method = Column(String(10), nullable=False)
    query = Column(Text, nullable=True)
    company_code = Column(String(50), nullable=True, index=True)
    ip_address = Column(String(45), nullable=True)
    status_code = Column(Integer, nullable=True, index=True)
    start_time = Column(DateTime, nullable=False)
    end_time = Column(DateTime, nullable=True)
    duration_ms = Column(Float, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)

    user = relationship("User")
    events = relationship(
        "RequestLifecycleEvent",
        back_populates="log",
        cascade="all, delete-orphan",
        order_by="RequestLifecycleEvent.sequence_order",
    )


class RequestLifecycleEvent(Base):
    """Individual stage event within a request lifecycle (auth, agent node, etc.)."""
    __tablename__ = "request_lifecycle_events"

    id = Column(Integer, primary_key=True, index=True)
    request_log_id = Column(
        Integer,
        ForeignKey("request_lifecycle_logs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type = Column(String(50), nullable=False, index=True)
    stage_name = Column(String(100), nullable=False, index=True)
    sequence_order = Column(Integer, nullable=False, default=0)
    start_time = Column(DateTime, nullable=False)
    end_time = Column(DateTime, nullable=True)
    duration_ms = Column(Float, nullable=True)
    input_json = Column(Text, nullable=True)
    output_json = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="success")
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)

    log = relationship("RequestLifecycleLog", back_populates="events")


# =============================================================================
# Dashboard & Widgets
# =============================================================================
class Dashboard(Base):
    __tablename__ = "dashboards"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True) # Add index
    name = Column(String(255), nullable=False)
    description = Column(String(1000), nullable=True)
    is_default = Column(Integer, default=0)  # 1 for default, 0 for not default
    layout_config = Column(Text, nullable=True) # JSON string of layout configuration
    role_permissions = Column(String(2000), default='[]', nullable=True)  # JSON array: ["sales", "marketing"]
    is_public = Column(Integer, default=0)  # 1 = public (anyone can read), 0 = private
    # Per-dashboard auto-refresh. NULL = manual only (inherits nothing from connection).
    # Minimum enforced by the API: 15 minutes.
    refresh_interval_minutes = Column(Integer, nullable=True)
    next_refresh_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    owner = relationship("User")
    widgets = relationship("DashboardWidget", back_populates="dashboard")
    
    def get_visible_roles(self) -> List[str]:
        """Get roles that can see this dashboard (role tags)."""
        if not self.role_permissions:
            return []
        try:
            data = json.loads(self.role_permissions)
            if isinstance(data, dict):  # Old format - extract keys
                return list(data.keys())
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []
    
    def set_visible_roles(self, roles: List[str]) -> None:
        """Store visible roles as JSON array."""
        self.role_permissions = json.dumps(roles) if roles else '[]'
    
    # User-specific permissions: {"user_id": "permission"}
    user_permissions = Column(Text, nullable=True)  # No default for MySQL TEXT compatibility
    
    def get_user_permissions(self) -> Dict[int, str]:
        """Parse and return user_id->permission mapping."""
        if not self.user_permissions:
            return {}
        try:
            return {int(k): v for k, v in json.loads(self.user_permissions).items()}
        except (json.JSONDecodeError, ValueError):
            return {}
    
    def set_user_permissions(self, permissions: Dict[int, str]) -> None:
        """Store user-specific permissions as JSON."""
        self.user_permissions = json.dumps({str(k): v for k, v in permissions.items()}) if permissions else '{}'


class PinnedDashboard(Base):
    __tablename__ = "pinned_dashboards"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    dashboard_id = Column(Integer, ForeignKey("dashboards.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint('user_id', 'dashboard_id', name='uq_user_dashboard_pin'),)

    user = relationship("User")
    dashboard = relationship("Dashboard")


class Chart(Base):
    __tablename__ = "charts"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True) 
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="SET NULL"), nullable=True, index=True)
    prompt = Column(String(1000), nullable=True)
    chart_type = Column(String(50), nullable=False)
    chart_data = Column(Text, nullable=False)
    table_name = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=utcnow)
    title = Column(String(255), nullable=True)
    sql_query = Column(Text, nullable=True)
    last_refreshed_at = Column(DateTime, nullable=True)
    refresh_interval_minutes = Column(Integer, nullable=True)
    is_refreshing = Column(Integer, default=0)
    refresh_started_at = Column(DateTime, nullable=True)
    last_refresh_error = Column(Text, nullable=True)
    is_high_priority = Column(Integer, default=0, index=True)
    is_frozen = Column(Integer, default=0, nullable=False)  # 1 = frozen (connection soft-deleted, no more refreshes)
    owner = relationship("User")
    connection = relationship("Connection", back_populates="charts")


class DashboardWidget(Base):
    __tablename__ = "dashboard_widgets"
    id = Column(Integer, primary_key=True, index=True)
    dashboard_id = Column(Integer, ForeignKey("dashboards.id"), nullable=False, index=True) # Add index
    chart_id = Column(Integer, ForeignKey("charts.id"), nullable=True, index=True) # Changed to reference charts table
    widget_type = Column(String(100), nullable=False)
    title = Column(String(255), nullable=False)
    position_x = Column(Integer, default=0)
    position_y = Column(Integer, default=0)
    width = Column(Float, default=6.0)
    height = Column(Float, default=4.0)
    widget_config = Column(Text, nullable=True)  # JSON string of widget configuration
    # Per-widget auto-refresh override. NULL = inherit the dashboard's interval.
    # Minimum enforced by the API: 15 minutes.
    refresh_interval_minutes = Column(Integer, nullable=True)
    next_refresh_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    dashboard = relationship("Dashboard", back_populates="widgets")
    chart = relationship("Chart")
    alerts = relationship("AlertDefinition", back_populates="widget", cascade="all, delete-orphan")


class DashboardVersion(Base):
    __tablename__ = "dashboard_versions"
    id = Column(Integer, primary_key=True, index=True)
    dashboard_id = Column(Integer, ForeignKey("dashboards.id"), nullable=False)
    
    # Snapshot of the dashboard state for this version
    layout_config_snapshot = Column(Text, nullable=True)    
    widgets_snapshot = Column(Text, nullable=False)           
    
    # Context for why this version was created
    triggering_prompt = Column(String(1000), nullable=True) 
    
    created_at = Column(DateTime, default=utcnow)
    
    dashboard = relationship("Dashboard")


class DashboardLog(Base):
    __tablename__ = "dashboard_logs"

    id = Column(Integer, primary_key=True, index=True)
    dashboard_id = Column(Integer, ForeignKey("dashboards.id", ondelete="SET NULL"), nullable=True, index=True)
    dashboard_name = Column(String(255), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    user_name = Column(String(100), nullable=False)

    # e.g. dashboard_created, dashboard_updated, dashboard_deleted,
    #      widget_added, widget_removed, widget_updated,
    #      permissions_updated, dashboard_reverted
    action = Column(String(50), nullable=False, index=True)

    # Human-readable sentence: "alice created widget 'Total Sales' using prompt '...'"
    action_label = Column(String(500), nullable=False)

    # "user" for manual actions, "ai" for AI-assistant-driven changes
    triggered_by = Column(String(10), nullable=False, default="user")

    # The prompt that caused the AI to make the change (null for user actions)
    prompt = Column(Text, nullable=True)

    # JSON snapshots — only keys that actually changed are stored
    before_state = Column(Text, nullable=True)
    after_state = Column(Text, nullable=True)

    created_at = Column(DateTime, default=utcnow, index=True)

    actor = relationship("User", foreign_keys=[user_id])
    dashboard = relationship("Dashboard", foreign_keys=[dashboard_id])


# =============================================================================
# Auth Sessions & Security Events (AUTH-001)
# =============================================================================
class AuthSession(Base):
    """Per-device auth session. JWT access jti == AuthSession.id."""
    __tablename__ = "auth_sessions"

    id = Column(String(36), primary_key=True)  # access jti (uuid4)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_version_at_issue = Column(Integer, nullable=False, default=0)
    refresh_jti = Column(String(36), unique=True, nullable=True, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    revoked_at = Column(DateTime, nullable=True, index=True)
    revoke_reason = Column(String(64), nullable=True)
    user_agent = Column(String(512), nullable=True)
    ip = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    last_seen_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="auth_sessions")


class SecurityEvent(Base):
    """Auth-focused security audit trail (revocation, denied token use)."""
    __tablename__ = "security_events"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event_type = Column(String(64), nullable=False, index=True)
    detail = Column(Text, nullable=True)  # JSON string
    ip = Column(String(64), nullable=True)
    request_id = Column(String(36), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False, index=True)


# =============================================================================
# Audit Logging
# =============================================================================
class AuditLog(Base):
    """
    Centralized audit log for tracking all user-driven CREATE, UPDATE, DELETE actions
    on Dashboards, Widgets, Charts, and Reports.
    
    Core Fields (Mandatory):
    - id: unique identifier for each log entry
    - user_id: identifies the user performing the action
    - action_type: CREATE, UPDATE, DELETE
    - resource_type: type of entity (dashboard, widget, chart, report)
    - resource_id: unique identifier of the affected entity
    - timestamp: when the action occurred
    
    Change Tracking:
    - before_state: state before modification (UPDATE/DELETE only, stored as JSON)
    - after_state: state after modification (CREATE/UPDATE only, stored as JSON)
    
    Metadata:
    - module_name: name of the module (e.g., "charts", "dashboards", "widgets", "reports")
    - operation_status: SUCCESS or FAILURE
    - error_message: error details if operation failed
    - request_metadata: contextual info (IP address, request_id)
    """
    __tablename__ = "audit_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    action_type = Column(String(20), nullable=False, index=True)  # CREATE, UPDATE, DELETE
    resource_type = Column(String(50), nullable=False, index=True)  # dashboard, widget, chart, report
    resource_id = Column(Integer, nullable=False, index=True)
    timestamp = Column(DateTime, nullable=False, default=utcnow, index=True)
    
    # State changes (JSON stored as text)
    before_state = Column(Text, nullable=True)  # JSON object of fields before change
    after_state = Column(Text, nullable=True)   # JSON object of fields after change
    
    # Metadata
    module_name = Column(String(50), nullable=False, index=True)  # charts, dashboards, widgets, reports
    operation_status = Column(String(20), nullable=False, default="SUCCESS")  # SUCCESS, FAILURE
    error_message = Column(Text, nullable=True)  # Error details if failure
    request_metadata = Column(Text, nullable=True)  # JSON: {ip_address, request_id, etc}
    
    created_at = Column(DateTime, nullable=False, default=utcnow)
    
    __table_args__ = (
        # Composite index for common queries
        # Find all actions by user on a specific resource type
        # Find all actions on a specific resource
        # Find all actions in a time range
    )
    
    user = relationship("User")
    
    def get_before_state(self) -> Dict:
        """Parse and return before_state JSON."""
        if not self.before_state:
            return {}
        try:
            return json.loads(self.before_state)
        except (json.JSONDecodeError, TypeError):
            return {}
    
    def set_before_state(self, state: Dict) -> None:
        """Store before_state as JSON."""
        self.before_state = json.dumps(state) if state else None
    
    def get_after_state(self) -> Dict:
        """Parse and return after_state JSON."""
        if not self.after_state:
            return {}
        try:
            return json.loads(self.after_state)
        except (json.JSONDecodeError, TypeError):
            return {}
    
    def set_after_state(self, state: Dict) -> None:
        """Store after_state as JSON."""
        self.after_state = json.dumps(state) if state else None
    
    def get_request_metadata(self) -> Dict:
        """Parse and return request_metadata JSON."""
        if not self.request_metadata:
            return {}
        try:
            return json.loads(self.request_metadata)
        except (json.JSONDecodeError, TypeError):
            return {}
    
    def set_request_metadata(self, metadata: Dict) -> None:
        """Store request_metadata as JSON."""
        self.request_metadata = json.dumps(metadata) if metadata else None


# =============================================================================
# Alerts
# =============================================================================
class AlertDefinition(Base):
    __tablename__ = "alert_definitions"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    widget_id = Column(Integer, ForeignKey("dashboard_widgets.id", ondelete="CASCADE"), nullable=False, index=True)
    alert_name = Column(String(255), default="Unnamed Alert")
    operator = Column(String(10), nullable=False)  # '>', '<', '>=', '<=', '=='
    threshold = Column(Float, nullable=False)
    cooldown_seconds = Column(Integer, default=300) 
    is_active = Column(Integer, default=1)
    send_email = Column(Integer, default=0, nullable=False)
    recipient_emails = Column(String(1000), nullable=True)  # JSON array of additional email recipients
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    
    # Relationships
    owner = relationship("User")
    widget = relationship("DashboardWidget", back_populates="alerts")
    
    def get_all_recipient_emails(self) -> List[str]:
        """
        Get all recipient emails for this alert.
        Combines owner's notification emails with additional recipients.
        Returns list of unique email addresses.
        """
        emails = set()
        
        # Add owner's notification emails
        if self.owner:
            owner_emails = self.owner.get_notification_emails()
            emails.update(owner_emails)
        
        # Add additional recipients from recipient_emails field
        if self.recipient_emails:
            try:
                additional = json.loads(self.recipient_emails)
                if isinstance(additional, list):
                    emails.update([e.strip() for e in additional if e and isinstance(e, str)])
            except (json.JSONDecodeError, TypeError):
                pass
        
        return sorted(list(emails))
    
    def set_recipient_emails(self, emails: List[str]) -> None:
        """
        Store additional recipient emails as JSON array.
        Filters out owner's notification emails to avoid duplication.
        """
        if not emails:
            self.recipient_emails = None
            return
        
        # Get owner's emails to exclude them
        owner_emails = set()
        if self.owner:
            owner_emails = set(self.owner.get_notification_emails())
        
        # Filter out owner emails and duplicates
        additional = list(set(
            e.strip() for e in emails 
            if e and isinstance(e, str) and e.strip() not in owner_emails
        ))
        
        if additional:
            self.recipient_emails = json.dumps(sorted(additional))
        else:
            self.recipient_emails = None


class AlertHistory(Base):
    __tablename__ = "alert_history"
    
    id = Column(Integer, primary_key=True, index=True)
    alert_id = Column(Integer, ForeignKey("alert_definitions.id", ondelete="CASCADE"), nullable=False, index=True)
    
    triggered_value = Column(Float, nullable=False)
    state = Column(String(50), nullable=False)  # 'TRIGGERED', 'RESOLVED'
    triggered_at = Column(DateTime, default=utcnow)
    
    alert = relationship("AlertDefinition")


# =============================================================================
# Chat
# =============================================================================
class ChatSession(Base):
    __tablename__ = "chat_sessions"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True) 
    session_name = Column(String(255), nullable=False)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=True, index=True)
    group_id = Column(
        Integer, ForeignKey("connection_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    company_code = Column(String(50), nullable=True, index=True)
    database_name = Column(String(255), nullable=True)
    schema_name = Column(String(255), nullable=True)
    scope_status = Column(String(32), nullable=False, default="ready", index=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    is_active = Column(Integer, default=1)
    is_playground = Column(Integer, default=0, index=True)
    # standard = bound to one connection XOR one group. leftover "unified"
    # rows are treated the same once they have a connection_id or group_id.
    session_kind = Column(String(16), nullable=False, default="standard", server_default="standard")
    # Set on hidden per-source branch sessions owned by a unified session.
    parent_session_id = Column(Integer, nullable=True, index=True)
    owner = relationship("User")
    connection = relationship("Connection", back_populates="chat_sessions")
    group = relationship("ConnectionGroup")


class ChatSessionSource(Base):
    """Knowledge source attached to a unified chat session."""

    __tablename__ = "chat_session_sources"
    id = Column(Integer, primary_key=True, autoincrement=True)
    # No DB-level FKs (see migration 066); orphans are dropped by the engine.
    session_id = Column(Integer, nullable=False, index=True)
    # connection | group | document
    source_kind = Column(String(16), nullable=False)
    connection_id = Column(Integer, nullable=True, index=True)
    group_id = Column(Integer, nullable=True, index=True)
    # Hidden standard session the NL-SQL graph runs under for this source.
    branch_session_id = Column(Integer, nullable=True)
    # Branch is paused on a clarification interrupt awaiting the user's answer.
    pending_interrupt = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class EngineMemory(Base):
    """Clarifications the user answered, reused so the engine does not ask twice."""

    __tablename__ = "engine_memory"
    id = Column(Integer, primary_key=True, autoincrement=True)
    company_code = Column(String(50), nullable=False, index=True)
    user_id = Column(Integer, nullable=True, index=True)
    source_signature = Column(String(255), nullable=False, default="")
    question_text = Column(Text, nullable=False)
    question_terms = Column(Text, nullable=False)
    clarification_question = Column(Text, nullable=True)
    answer_text = Column(Text, nullable=False)
    hits = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=utcnow, nullable=False)
    last_used_at = Column(DateTime, nullable=True)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(Integer, ForeignKey("chat_sessions.id"), nullable=False, index=True) # Add index
    message_type = Column(String(50), nullable=False)
    content = Column(Text, nullable=False)
    chart_data = Column(Text, nullable=True)
    thought_process = Column(Text, nullable=True)
    interrupt_type = Column(String(64), nullable=True)
    planner_payload = Column(Text, nullable=True)
    planner_answers = Column(Text, nullable=True)
    steps_log = Column(Text, nullable=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=True)
    table_name = Column(String(255), nullable=True)
    prompt = Column(String(1000), nullable=True)
    request_time = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    session = relationship("ChatSession")
    connection = relationship("Connection", back_populates="chat_messages")


class DashboardChatSession(Base):
    __tablename__ = "dashboard_chat_sessions"
    id = Column(Integer, primary_key=True, index=True)
    session_name = Column(String(255), nullable=False) 
    dashboard_id = Column(Integer, ForeignKey("dashboards.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    focus_widget_id = Column(Integer, ForeignKey("dashboard_widgets.id"), nullable=True)
    # Stores pending alert params (JSON) between preview and user confirmation turns
    pending_alert_config = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (UniqueConstraint('dashboard_id', 'user_id', name='_dashboard_user_session_uc'),)
    dashboard = relationship("Dashboard")
    owner = relationship("User")


class DashboardChatMessage(Base):
    __tablename__ = "dashboard_chat_messages"
    id = Column(Integer, primary_key=True, index=True)
    dashboard_id = Column(Integer, ForeignKey("dashboards.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dashboard_chat_sessions.id"), nullable=False)
    message_type = Column(String(50), nullable=False)  # 'user' or 'assistant'
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    session = relationship("DashboardChatSession")
    dashboard = relationship("Dashboard")


class ReportChatMessage(Base):
    __tablename__ = "report_chat_messages"
    id = Column(Integer, primary_key=True, index=True)
    report_id = Column(Integer, ForeignKey("reports.id"), nullable=False)
    message_type = Column(String(50), nullable=False)  # 'user' or 'assistant'
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    report = relationship("Report")


# =============================================================================
# Feedback & Rules
# =============================================================================
class Feedback(Base):
    __tablename__ = "feedback"
    __table_args__ = (
        Index(
            "idx_feedback_message_lookup",
            "company_id",
            "user_id",
            "session_id",
            "message_id",
            "created_at",
            "id",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    qdrant_point_id = Column(String(36), nullable=False, unique=True, index=True)
    company_id = Column(String(50), nullable=False, index=True)  # stores company.code
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    session_id = Column(Integer, nullable=True)
    message_id = Column(Integer, nullable=True)
    feedback_type = Column(String(20), nullable=False)  # 'satisfied' | 'not_satisfied'
    user_comment = Column(Text, nullable=True)
    original_query = Column(Text, nullable=True)
    original_sql = Column(Text, nullable=True)
    proposed_sql = Column(Text, nullable=True)
    accepted_sql_index = Column(Integer, nullable=True)
    regenerated_at = Column(DateTime, nullable=True)
    regeneration_status = Column(String(20), nullable=True)
    regeneration_error = Column(Text, nullable=True)
    rule_text = Column(Text, nullable=True)
    relevance_score = Column(Integer, nullable=True)  # non-data feedback: LLM relevance 0-100
    is_migrated = Column(Integer, default=0, nullable=False)  # imported via export/import, not native to this company
    is_active = Column(Integer, default=1, nullable=False)
    review_status = Column(String(20), default="pending", nullable=False, index=True)
    reviewed_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    reviewed_at = Column(DateTime, nullable=True)
    review_notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    connection = relationship("Connection")
    owner = relationship("User", foreign_keys=[user_id])
    reviewer = relationship("User", foreign_keys=[reviewed_by_user_id])


class LearningIntent(Base):
    """Pending teaching messages (is_learning) awaiting admin approval."""

    __tablename__ = "learning_intents"
    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(String(50), nullable=False, index=True)
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    session_id = Column(Integer, nullable=True)
    message_id = Column(Integer, nullable=True)
    original_query = Column(Text, nullable=False)
    learning_type = Column(String(50), nullable=False, default="none")
    extracted_rule = Column(Text, nullable=False)
    proposal_json = Column(Text, nullable=True)
    applied_record_key = Column(String(512), nullable=True)
    status = Column(String(20), nullable=False, default="pending", index=True)
    instruction_point_id = Column(String(36), nullable=False, unique=True, index=True)
    reviewed_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    reviewed_at = Column(DateTime, nullable=True)
    review_notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    connection = relationship("Connection")
    owner = relationship("User", foreign_keys=[user_id])
    reviewer = relationship("User", foreign_keys=[reviewed_by_user_id])


class AdminQueryTrainingExample(Base):
    __tablename__ = "admin_query_training_examples"
    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(String(50), nullable=False, index=True)  # stores company.code
    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), nullable=False, index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    approved_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    label = Column(String(255), nullable=True)
    question = Column(Text, nullable=False)
    sql_query = Column(Text, nullable=False)
    response_type = Column(String(50), nullable=True)
    response_content = Column(Text, nullable=True)
    response_payload = Column(Text(16777215), nullable=True)
    approval_notes = Column(Text, nullable=True)
    is_active = Column(Integer, default=1, nullable=False, index=True)
    approved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    connection = relationship("Connection")
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    approved_by = relationship("User", foreign_keys=[approved_by_user_id])



# =============================================================================
# Reports
# =============================================================================
class Report(Base):
    __tablename__ = "reports"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True) # Add index
    name = Column(String(255), nullable=False)
    description = Column(String(1000), nullable=True)
    is_default = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    owner = relationship("User")
    widgets = relationship("ReportWidget", back_populates="report")


class PinnedReport(Base):
    __tablename__ = "pinned_reports"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    report_id = Column(Integer, ForeignKey("reports.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint('user_id', 'report_id', name='uq_user_report_pin'),)

    user = relationship("User")
    report = relationship("Report")


class ReportWidget(Base):
    __tablename__ = "report_widgets"
    id = Column(Integer, primary_key=True, index=True)
    report_id = Column(Integer, ForeignKey("reports.id"), nullable=False, index=True) # Add index
    chart_id = Column(Integer, ForeignKey("charts.id"), nullable=True, index=True)
    widget_type = Column(String(100), nullable=False, default="table") # Defaulting to table for reports
    title = Column(String(255), nullable=False)
    position = Column(Integer, default=0) # Order of widget in the report
    widget_config = Column(Text, nullable=True)  # JSON string for any extra config
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    report = relationship("Report", back_populates="widgets")
    chart = relationship("Chart")


class ReportVersion(Base):
    __tablename__ = "report_versions"
    id = Column(Integer, primary_key=True, index=True)
    report_id = Column(Integer, ForeignKey("reports.id"), nullable=False)
    chart_id = Column(Integer, ForeignKey("charts.id"), nullable=False)
    
    # Snapshot of the state for this version
    sql_query = Column(Text, nullable=True)
    chart_data = Column(Text, nullable=False) # JSON string of the data
    widget_config_snapshot = Column(Text, nullable=True)

    # Context for why this version was created
    triggering_prompt = Column(String(1000), nullable=True) 
    
    created_at = Column(DateTime, default=utcnow)
    
    report = relationship("Report")
    chart = relationship("Chart")


class ReportEmailSchedule(Base):
    """Model for scheduled report email delivery."""
    __tablename__ = "report_email_schedules"
    id = Column(Integer, primary_key=True, index=True)
    report_id = Column(Integer, ForeignKey("reports.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    
    # Recipients (JSON array of email strings)
    recipient_emails = Column(Text, nullable=False)
    include_sender = Column(Integer, default=1)
    
    # Schedule Configuration
    frequency = Column(String(20), nullable=False)  # 'daily', 'weekly', 'monthly'
    schedule_time = Column(String(10), nullable=False)  # 'HH:MM' format (24h)
    day_of_week = Column(Integer, nullable=True)  # 0-6 (Mon-Sun) for weekly
    day_of_month = Column(Integer, nullable=True)  # 1-31 for monthly
    timezone = Column(String(50), default='UTC')  # User timezone e.g. 'Asia/Kolkata'
    
    # Email customization
    custom_subject = Column(String(200), nullable=True)
    custom_message = Column(String(500), nullable=True)
    
    # Status and tracking
    is_active = Column(Integer, default=1)
    last_sent_at = Column(DateTime, nullable=True)
    next_run_at = Column(DateTime, nullable=True, index=True)
    
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    
    # Relationships
    report = relationship("Report")
    owner = relationship("User")


# =============================================================================
# Integrations (Shopify, Airbyte)
# =============================================================================
class DashboardEmailSchedule(Base):
    """Model for scheduled dashboard email delivery (PDF attached)."""
    __tablename__ = "dashboard_email_schedules"
    id = Column(Integer, primary_key=True, index=True)
    dashboard_id = Column(Integer, ForeignKey("dashboards.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    recipient_emails = Column(Text, nullable=False)  # JSON array of email strings
    include_sender = Column(Integer, default=1)

    frequency = Column(String(20), nullable=False)   # 'daily', 'weekly', 'monthly'
    schedule_time = Column(String(10), nullable=False)  # 'HH:MM' 24h
    day_of_week = Column(Integer, nullable=True)     # 0-6 for weekly
    day_of_month = Column(Integer, nullable=True)    # 1-31 for monthly
    timezone = Column(String(50), default='UTC')

    custom_subject = Column(String(200), nullable=True)
    custom_message = Column(String(500), nullable=True)

    is_active = Column(Integer, default=1)
    last_sent_at = Column(DateTime, nullable=True)
    next_run_at = Column(DateTime, nullable=True, index=True)

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    dashboard = relationship("Dashboard")
    owner = relationship("User")


class ScheduleRunLog(Base):
    """Execution log for every scheduled email run (both report and dashboard)."""
    __tablename__ = "schedule_run_logs"
    id = Column(Integer, primary_key=True, index=True)
    schedule_type = Column(String(20), nullable=False)   # 'report' | 'dashboard'
    schedule_id = Column(Integer, nullable=False, index=True)
    status = Column(String(20), nullable=False)           # 'running' | 'success' | 'failed' | 'skipped'
    run_at = Column(DateTime, nullable=False)             # the ETA / triggered_at value
    started_at = Column(DateTime, default=utcnow)
    finished_at = Column(DateTime, nullable=True)
    recipient_count = Column(Integer, nullable=True)
    error_message = Column(Text, nullable=True)
    next_run_enqueued_at = Column(DateTime, nullable=True)


class ShopifyInstallation(Base):
    __tablename__ = "shopify_installations"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    shop = Column(String(255), nullable=False, index=True)
    access_token = Column(String(255), nullable=False)
    scope = Column(Text, nullable=True)
    installed_at = Column(DateTime, default=utcnow)
    owner = relationship("User")
    __table_args__ = (UniqueConstraint('user_id', 'shop', name='_user_shop_uc'),)


class ShopifyIngestion(Base):
    __tablename__ = "shopify_ingestions"
    id = Column(Integer, primary_key=True, index=True)
    installation_id = Column(Integer, ForeignKey("shopify_installations.id"), nullable=False, index=True)
    schema_name = Column(String(255), nullable=False)
    status = Column(String(50), default="pending")  # pending, initializing, syncing, active, failed
    airbyte_source_id = Column(String(255), nullable=True)
    airbyte_destination_id = Column(String(255), nullable=True)
    airbyte_connection_id = Column(String(255), nullable=True)
    airbyte_last_job_id = Column(String(255), nullable=True)
    last_dbt_job_id = Column(String(255), nullable=True)  # Stores last job that triggered dbt
    last_sync_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class EcommerceDashboardTemplate(Base):
    __tablename__ = "ecommerce_dashboard_templates"
    id = Column(Integer, primary_key=True, index=True)
    dashboard_name = Column(String(255), nullable=False)
    dashboard_slug = Column(String(255), nullable=False, index=True)
    kpi_name = Column(String(255), nullable=False, unique=True)
    widget_type = Column(String(50), nullable=False) # e.g., metric, line, pie
    layout_config = Column(Text, nullable=True) # JSON object with position and size {x, y, w, h}
    kpi_category = Column(String(100), nullable=False)
    definition = Column(Text, nullable=False)
    sql_query = Column(Text, nullable=True)
    shopify_query = Column(Text, nullable=True)
    is_active = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class EcommerceReportTemplate(Base):
    __tablename__ = "ecommerce_report_templates"
    id = Column(Integer, primary_key=True, index=True)
    report_name = Column(String(255), nullable=False)
    report_slug = Column(String(255), nullable=False, index=True)
    report_title = Column(String(255), nullable=False, unique=True)
    report_category = Column(String(100), nullable=False)
    definition = Column(Text, nullable=False)
    sql_query = Column(Text, nullable=True)
    shopify_query = Column(Text, nullable=True)
    is_active = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class KBPipelineArtifact(Base):
    __tablename__ = "kb_pipeline_artifacts"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    company_code    = Column(String(100), nullable=False, index=True)
    connection_id   = Column(Integer, nullable=False, default=0)
    run_id          = Column(String(64), nullable=True)
    current_gate    = Column(String(32), nullable=True)   # join_clarification | approval_gate | NULL
    kb_records      = Column(Text, nullable=True)   # LONGTEXT via migration DDL
    graph_data      = Column(Text, nullable=True)   # LONGTEXT via migration DDL
    graph_version   = Column(String(64), nullable=True)
    graph_checksum  = Column(String(64), nullable=True)
    issues_log      = Column(Text, nullable=True)   # MEDIUMTEXT via migration DDL
    record_count    = Column(Integer, nullable=False, default=0)
    rejected_count  = Column(Integer, nullable=False, default=0)
    pipeline_status = Column(String(50), nullable=False, default="success")
    schema_version  = Column(String(20), nullable=False, default="1.0")
    created_at       = Column(DateTime, nullable=False, default=utcnow)
    updated_at       = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    pipeline_percent = Column(Integer, nullable=False, default=0)
    pipeline_step    = Column(Integer, nullable=False, default=0)
    started_at       = Column(DateTime, nullable=True)
    completed_at     = Column(DateTime, nullable=True)


class CompanyOnboardingJob(Base):
    __tablename__ = "company_onboarding_jobs"
    id               = Column(String(36), primary_key=True)  # uuid4 str, set by service.py
    company_code     = Column(String(100), nullable=False, index=True)
    connection_id    = Column(Integer, nullable=True)
    status           = Column(String(20), nullable=False, default="processing")
    percent          = Column(Integer, nullable=False, default=0)
    step             = Column(String(50), nullable=True)
    error            = Column(Text, nullable=True)
    company_profile  = Column(Text, nullable=True)
    glossary_preview = Column(JSON, nullable=True)
    source_urls      = Column(JSON, nullable=True)
    source_files     = Column(JSON, nullable=True)   # [{"filename", "s3_key"}, ...]
    created_at       = Column(DateTime, nullable=False, default=utcnow)
    updated_at       = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    completed_at     = Column(DateTime, nullable=True)


class DocumentConnection(Base):
    """1:1 sidecar for type=document connections. Keeps ingest off the hot connections table."""

    __tablename__ = "document_connections"

    connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True)
    ingest_job_id = Column(String(36), nullable=True, index=True)
    file_url = Column(String(1024), nullable=True)
    file_key = Column(String(512), nullable=True)
    filename = Column(String(255), nullable=True)
    ingest_status = Column(String(20), nullable=True)
    ingest_percent = Column(Integer, nullable=True)
    ingest_step = Column(String(50), nullable=True)
    chunk_count = Column(Integer, nullable=True)
    ingest_error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class DocIntelIngestJob(Base):
    """Phase-3 document intelligence ingest tracking (isolated from KB collections)."""

    __tablename__ = "doc_intel_ingest_jobs"

    id = Column(String(36), primary_key=True)
    company_code = Column(String(100), nullable=False, index=True)
    created_by_user_id = Column(Integer, nullable=True)
    connection_id = Column(Integer, nullable=True, index=True)
    filename = Column(String(255), nullable=False, default="")
    s3_key = Column(String(512), nullable=False, default="")
    s3_url = Column(String(1024), nullable=True)
    status = Column(String(20), nullable=False, default="queued", index=True)
    attempt = Column(Integer, nullable=False, default=0)
    percent = Column(Integer, nullable=False, default=0)
    step = Column(String(50), nullable=True)
    error = Column(Text, nullable=True)
    artifact_dir = Column(String(1024), nullable=True)
    index_dir = Column(String(1024), nullable=True)
    chunk_count = Column(Integer, nullable=True)
    pages_count = Column(Integer, nullable=True)
    completed_pages = Column(Integer, nullable=True)
    timing_json = Column(JSON, nullable=True)
    # Deterministic profile at ingest, enriched async by background.doc_intel_enrich.
    semantic_profile_json = Column(JSON, nullable=True)
    enrich_status = Column(String(20), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    completed_at = Column(DateTime, nullable=True)


class KBPipelineState(Base):
    __tablename__ = "kb_pipeline_state"

    id            = Column(Integer, primary_key=True, autoincrement=True)
    company_code  = Column(String(100), nullable=False)
    connection_id = Column(Integer, nullable=False)
    snapshot      = Column(JSON, nullable=True)    # {table: {count, columns[]}}
    doc_hashes    = Column(JSON, nullable=True)    # {filename: md5_hex}
    record_counts  = Column(JSON, nullable=True)    # {agent1: 10, agent2: 50, ...}
    doc_record_map = Column(JSON, nullable=True)    # {doc_hash: {agent3: [...], agent4: [...], ...}}
    created_at     = Column(DateTime, server_default=func.now())
    updated_at    = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("company_code", "connection_id", name="uq_company_connection"),
    )


# =============================================================================
# Knowledge Base HITL & Master Store Models
# =============================================================================

class KBPipelineRun(Base):
    __tablename__ = "kb_pipeline_runs"

    id                     = Column(BigInteger, primary_key=True, autoincrement=True)
    run_id                 = Column(String(64), nullable=False, unique=True, index=True)
    company_code           = Column(String(100), nullable=False, index=True)
    connection_id          = Column(Integer, nullable=False)
    priority               = Column(Integer, nullable=False, default=5)
    created_by             = Column(Integer, nullable=True)
    workflow_state         = Column(String(40), nullable=False)
    current_gate           = Column(String(40), nullable=True)
    current_round          = Column(Integer, nullable=False, default=0)
    schema_fingerprint     = Column(String(64), nullable=False)
    schema_snapshot_json   = Column(Text, nullable=False)
    document_manifest_json = Column(Text, nullable=False)
    plan_json              = Column(Text, nullable=True)
    input_snapshot_version = Column(Integer, nullable=True)
    capability_config_snapshot_json = Column(Text, nullable=True)
    queue_name             = Column(String(64), nullable=True)
    dispatch_status        = Column(String(32), nullable=True)
    queued_at              = Column(DateTime, nullable=True)
    last_progress_at       = Column(DateTime, nullable=True)
    blocking_reason        = Column(String(255), nullable=True)
    stage2_output_json     = Column(Text, nullable=True)
    discovery_summary_json = Column(Text, nullable=True)
    graph_version          = Column(String(64), nullable=True)
    started_at             = Column(DateTime, nullable=True)
    completed_at           = Column(DateTime, nullable=True)
    failure_json           = Column(Text, nullable=True)
    created_at             = Column(DateTime, default=utcnow, nullable=False)
    updated_at             = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class KBConnectionCapabilityProfile(Base):
    __tablename__ = "kb_connection_capability_profiles"

    id              = Column(BigInteger, primary_key=True, autoincrement=True)
    profile_id      = Column(String(64), nullable=False, unique=True, index=True)
    profile_version = Column(Integer, nullable=False)
    company_code    = Column(String(100), nullable=False, index=True)
    connection_id   = Column(Integer, nullable=False, index=True)
    created_by      = Column(Integer, nullable=True)
    status          = Column(String(32), nullable=False, index=True)
    blocking_reason = Column(String(64), nullable=True)
    profile_json    = Column(Text, nullable=False)
    verified_at     = Column(DateTime, nullable=False)
    expires_at      = Column(DateTime, nullable=False, index=True)
    created_at      = Column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        Index(
            "ix_kb_capability_profile_scope_verified",
            "company_code",
            "connection_id",
            "verified_at",
        ),
    )


class KBHitlQueue(Base):
    __tablename__ = "kb_hitl_queue"

    id                     = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code           = Column(String(100), nullable=False, index=True)
    connection_id          = Column(Integer, nullable=False, default=0)
    run_id                 = Column(String(64), nullable=False)
    gate                   = Column(String(32), nullable=False)            # join_clarification | approval_gate
    round                  = Column(Integer, nullable=False, default=1)
    question_type          = Column(String(40), nullable=True)
    domain                 = Column(String(40), nullable=True)
    subject_key            = Column(String(512), nullable=True)
    claim_id               = Column(String(96), nullable=True)
    linked_kind            = Column(String(32), nullable=True)
    linked_id              = Column(BigInteger, nullable=True)
    blocking               = Column(Integer, nullable=False, default=1)
    question_id            = Column(String(64), nullable=False)
    payload_json           = Column(Text, nullable=False)
    status                 = Column(String(20), nullable=False, default="pending") # pending | answered | skipped | expired
    answer_json            = Column(Text, nullable=True)
    validation_error_json  = Column(Text, nullable=True)
    supersedes_question_id = Column(String(64), nullable=True)
    answered_by            = Column(Integer, nullable=True)
    created_at             = Column(DateTime, default=utcnow, nullable=False)
    answered_at            = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("run_id", "gate", "question_id", name="uq_hitl_question"),
    )


class KBKnowledgeEntity(Base):
    __tablename__ = "kb_knowledge_entities"

    id                   = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code         = Column(String(100), nullable=False, index=True)
    connection_id        = Column(Integer, nullable=False, default=0)
    run_id               = Column(String(64), nullable=True)
    record_key           = Column(String(512), nullable=True)
    entity_type          = Column(String(20), nullable=False)            # table | column
    table_name           = Column(String(128), nullable=False)
    column_name          = Column(String(128), nullable=True)
    business_name        = Column(String(255), nullable=True)
    technical_description = Column(Text, nullable=True)
    source_description    = Column(Text, nullable=True)
    ai_description       = Column(Text, nullable=True)  # compatibility alias; never authoritative
    ai_proposed_description = Column(Text, nullable=True)
    business_description = Column(Text, nullable=True)
    approved_description = Column(Text, nullable=True)
    description_source   = Column(String(64), nullable=True)
    description_confidence = Column(Float, nullable=True)
    data_type            = Column(String(64), nullable=True)
    is_primary_key       = Column(Integer, nullable=False, default=0)
    pk_source            = Column(String(32), nullable=True, default="ddl") # ddl | inferred | none
    is_recommended       = Column(Integer, nullable=False, default=1)
    is_sensitive         = Column(Integer, nullable=False, default=0)
    is_categorical       = Column(Integer, nullable=False, default=0)
    categorical_values   = Column(Text, nullable=True)
    approval_status      = Column(String(20), nullable=False, default="pending_review") # pending_review|approved|rejected|stale
    governance_state     = Column(String(32), nullable=True)
    is_current           = Column(Integer, nullable=False, default=0)
    version              = Column(Integer, nullable=False, default=1)
    approved_by          = Column(Integer, nullable=True)
    approved_at          = Column(DateTime, nullable=True)
    evidence_json        = Column(Text, nullable=True)
    source_claim_ids_json = Column(Text, nullable=True)
    evidence_ids_json    = Column(Text, nullable=True)
    validation_json      = Column(Text, nullable=True)
    resolution_json      = Column(Text, nullable=True)
    profile_json         = Column(Text, nullable=True)
    created_at           = Column(DateTime, default=utcnow, nullable=False)
    updated_at           = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("company_code", "connection_id", "run_id", "record_key", name="uq_kb_entities_run_record"),
    )


class KBKnowledgeRelationship(Base):
    __tablename__ = "kb_knowledge_relationships"

    id                          = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code                = Column(String(100), nullable=False, index=True)
    connection_id               = Column(Integer, nullable=False, default=0)
    run_id                      = Column(String(64), nullable=True)
    record_key                  = Column(String(512), nullable=True)
    left_table                  = Column(String(128), nullable=False)
    left_column                 = Column(String(128), nullable=False)
    right_table                 = Column(String(128), nullable=False)
    right_column                = Column(String(128), nullable=False)
    relationship_type           = Column(String(32), nullable=False, default="INFERRED")
    join_sql                    = Column(String(512), nullable=True)
    join_type                   = Column(String(20), nullable=False, default="INNER")
    confidence_score            = Column(Float, nullable=False, default=0.0)
    reason                      = Column(Text, nullable=True)
    is_recommended              = Column(Integer, nullable=False, default=1)
    approval_status             = Column(String(20), nullable=False, default="pending_review")
    governance_state            = Column(String(32), nullable=True)
    is_current                  = Column(Integer, nullable=False, default=0)
    version                     = Column(Integer, nullable=False, default=1)
    approved_by                 = Column(Integer, nullable=True)
    approved_at                 = Column(DateTime, nullable=True)
    evidence_json               = Column(Text, nullable=True)
    source_claim_ids_json        = Column(Text, nullable=True)
    validation_json             = Column(Text, nullable=True)
    resolution_json             = Column(Text, nullable=True)
    relationship_semantics_json = Column(Text, nullable=True)
    policy_version              = Column(String(64), nullable=True)
    created_at                  = Column(DateTime, default=utcnow, nullable=False)
    updated_at                  = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("company_code", "connection_id", "run_id", "record_key", name="uq_kb_relationships_run_record"),
    )


class KBKnowledgeRule(Base):
    __tablename__ = "kb_knowledge_rules"

    id                   = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code         = Column(String(100), nullable=False, index=True)
    connection_id        = Column(Integer, nullable=False, default=0)
    run_id               = Column(String(64), nullable=True)
    record_key           = Column(String(512), nullable=True)
    rule_type            = Column(String(32), nullable=False)            # metric|kpi|business_rule|mandatory_filter|glossary|role_mapping
    rule_name            = Column(String(255), nullable=False)
    description          = Column(Text, nullable=True)
    target_table         = Column(String(128), nullable=True)
    target_column        = Column(String(128), nullable=True)
    formula_sql          = Column(Text, nullable=True)
    aggregation          = Column(String(32), nullable=True)
    null_handling        = Column(String(32), nullable=True, default="COALESCE")
    synonyms_json        = Column(Text, nullable=True)
    base_entity          = Column(String(255), nullable=True)
    entity_grain         = Column(Text, nullable=True)
    valid_dimensions_json = Column(Text, nullable=True)
    default_filters_json = Column(Text, nullable=True)
    exclusions_json      = Column(Text, nullable=True)
    time_field           = Column(String(255), nullable=True)
    time_basis           = Column(String(64), nullable=True)
    currency             = Column(String(32), nullable=True)
    unit                 = Column(String(64), nullable=True)
    duplicate_handling   = Column(String(64), nullable=True)
    definition_owner     = Column(String(255), nullable=True)
    validation_cases_json = Column(Text, nullable=True)
    business_context     = Column(Text, nullable=True)
    is_recommended       = Column(Integer, nullable=False, default=1)
    approval_status      = Column(String(20), nullable=False, default="pending_review")
    governance_state     = Column(String(32), nullable=True)
    is_current           = Column(Integer, nullable=False, default=0)
    version              = Column(Integer, nullable=False, default=1)
    approved_by          = Column(Integer, nullable=True)
    approved_at          = Column(DateTime, nullable=True)
    evidence_json        = Column(Text, nullable=True)
    source_claim_ids_json = Column(Text, nullable=True)
    validation_json      = Column(Text, nullable=True)
    resolution_json      = Column(Text, nullable=True)
    dependency_keys_json = Column(Text, nullable=True)
    created_at           = Column(DateTime, default=utcnow, nullable=False)
    updated_at           = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("company_code", "connection_id", "run_id", "record_key", name="uq_kb_rules_run_record"),
    )


class KBKnowledgeClaim(Base):
    __tablename__ = "kb_knowledge_claims"

    id                  = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code        = Column(String(100), nullable=False, index=True)
    connection_id       = Column(Integer, nullable=False)
    run_id              = Column(String(64), nullable=False)
    claim_id            = Column(String(96), nullable=False)
    claim_type          = Column(String(48), nullable=False)
    subject_key         = Column(String(512), nullable=False)
    source_kind         = Column(String(32), nullable=False)
    claim_text          = Column(Text, nullable=False)
    source_excerpt      = Column(Text, nullable=True)
    source_doc_hash     = Column(String(64), nullable=True)
    source_locator_json = Column(Text, nullable=True)
    normalized_json     = Column(Text, nullable=True)
    validation_status   = Column(String(32), nullable=False, default="unvalidated")
    validation_json     = Column(Text, nullable=True)
    linked_kind         = Column(String(32), nullable=True)
    linked_id           = Column(BigInteger, nullable=True)
    created_at          = Column(DateTime, default=utcnow, nullable=False)
    updated_at          = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("company_code", "connection_id", "run_id", "claim_id", name="uq_kb_claim_scope_id"),
    )


class KBVectorOutbox(Base):
    __tablename__ = "kb_vector_outbox"

    id                = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code      = Column(String(100), nullable=False)
    connection_id     = Column(Integer, nullable=False)
    run_id            = Column(String(64), nullable=False)
    record_key        = Column(String(512), nullable=False)
    record_version    = Column(Integer, nullable=False)
    operation         = Column(String(12), nullable=False)
    idempotency_key   = Column(String(64), nullable=False, unique=True)
    payload_json      = Column(Text, nullable=False)
    status            = Column(String(20), nullable=False, default="pending")
    attempts          = Column(Integer, nullable=False, default=0)
    last_error_json   = Column(Text, nullable=True)
    locked_at         = Column(DateTime, nullable=True)
    next_attempt_at   = Column(DateTime, nullable=True)
    processed_at      = Column(DateTime, nullable=True)
    created_at        = Column(DateTime, default=utcnow, nullable=False)
    updated_at        = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        Index("idx_kb_vo_sched", "status", "next_attempt_at", "created_at"),
    )


class KBEvaluationRerunQueue(Base):
    __tablename__ = "kb_evaluation_rerun_queue"

    id                          = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code                = Column(String(100), nullable=False)
    connection_id               = Column(
        Integer,
        ForeignKey("connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id                      = Column(String(64), nullable=False)
    impacted_record_keys_json   = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    affected_tables_json        = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    affected_columns_json       = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    affected_relationships_json = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    invalidated_example_ids_json = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    status                      = Column(String(20), nullable=False, default="pending")
    attempts                    = Column(Integer, nullable=False, default=0)
    result_json                 = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)
    last_error_json             = Column(Text, nullable=True)
    locked_at                   = Column(DateTime, nullable=True)
    next_attempt_at             = Column(DateTime, nullable=True)
    processed_at                = Column(DateTime, nullable=True)
    created_at                  = Column(DateTime, default=utcnow, nullable=False)
    updated_at                  = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("run_id", name="uq_kb_eval_rerun_run"),
        Index("idx_kb_eval_rerun_sched", "status", "created_at"),
    )


class KBVectorIndexRun(Base):
    __tablename__ = "kb_vector_index_runs"

    id                 = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code       = Column(String(100), nullable=False)
    connection_id      = Column(Integer, nullable=False)
    run_id             = Column(String(64), nullable=False)
    status             = Column(String(32), nullable=False, default="vector_queued")
    phase              = Column(String(32), nullable=False, default="vector_queued")
    total_items        = Column(Integer, nullable=False, default=0)
    queued_items       = Column(Integer, nullable=False, default=0)
    in_progress_items  = Column(Integer, nullable=False, default=0)
    completed_items    = Column(Integer, nullable=False, default=0)
    failed_items       = Column(Integer, nullable=False, default=0)
    batches_completed  = Column(Integer, nullable=False, default=0)
    batches_total      = Column(Integer, nullable=False, default=0)
    last_progress_at   = Column(DateTime, nullable=True)
    started_at         = Column(DateTime, default=utcnow, nullable=False)
    updated_at         = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    completed_at       = Column(DateTime, nullable=True)
    last_error_json    = Column(Text, nullable=True)
    worker_id          = Column(String(128), nullable=True)

    __table_args__ = (
        UniqueConstraint("company_code", "connection_id", "run_id", name="uq_kb_vector_index_run"),
    )


# =============================================================================
# MetaKB — tenant-scoped warehouse catalog (Phase 1)
# Referential integrity enforced in repository code; no DB-level FK constraints.
# =============================================================================

_LONGTEXT = Text().with_variant(LONGTEXT(), "mysql")


class MetaKBDatabase(Base):
    """Catalog root: one row per logical connection (tenant-scoped)."""

    __tablename__ = "metakb_databases"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code = Column(String(100), nullable=False)
    connection_id = Column(Integer, nullable=False)
    engine = Column(String(32), nullable=False)
    visibility_fingerprint = Column(String(64), nullable=False)
    is_active = Column(Integer, nullable=False, default=1)
    is_full_sync = Column(Integer, nullable=False, default=1)
    agent_eager_values = Column(Integer, nullable=False, default=0)
    metadata_schedule_cron = Column(String(254), nullable=True)
    field_values_schedule_cron = Column(String(254), nullable=True)
    next_metadata_sync_at = Column(DateTime, nullable=True)
    next_field_values_sync_at = Column(DateTime, nullable=True)
    database_version_json = Column(_LONGTEXT, nullable=True)
    database_timezone = Column(String(64), nullable=True)
    initial_sync_status = Column(String(32), nullable=False, default="pending")
    current_generation = Column(BigInteger, nullable=False, default=0)
    completed_generation = Column(BigInteger, nullable=False, default=0)
    sensitivity_policy_version = Column(Integer, nullable=False, default=1)
    last_metadata_sync_at = Column(DateTime, nullable=True)
    last_analyze_at = Column(DateTime, nullable=True)
    last_field_values_sync_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "company_code",
            "connection_id",
            name="uq_metakb_db_company_connection",
        ),
        Index("ix_metakb_db_metadata_due", "is_active", "next_metadata_sync_at"),
        Index("ix_metakb_db_field_values_due", "is_active", "next_field_values_sync_at"),
        {"sqlite_autoincrement": True},
    )


class MetaKBTable(Base):
    """Table entity within a MetaKB catalog."""

    __tablename__ = "metakb_tables"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    database_id = Column(BigInteger, nullable=False)
    schema_name = Column(String(254), nullable=False, default="")
    name = Column(String(254), nullable=False)
    display_name = Column(String(254), nullable=True)
    database_description = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    entity_type = Column(String(254), nullable=True)
    database_position = Column(Integer, nullable=False, default=0)
    visibility_type = Column(String(32), nullable=True)
    initial_sync_status = Column(String(32), nullable=False, default="incomplete")
    active = Column(Integer, nullable=False, default=1)
    observed_generation = Column(BigInteger, nullable=False, default=0)
    deactivated_at = Column(DateTime, nullable=True)
    archived_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "database_id",
            "schema_name",
            "name",
            name="uq_metakb_table_identity",
        ),
        Index("ix_metakb_table_active", "database_id", "active"),
        Index("ix_metakb_table_generation", "database_id", "observed_generation"),
    )


class MetaKBField(Base):
    """Flat column metadata within a MetaKB table (no nested parent_id in Phase 1)."""

    __tablename__ = "metakb_fields"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    table_id = Column(BigInteger, nullable=False)
    name = Column(String(254), nullable=False)
    display_name = Column(String(254), nullable=True)
    database_description = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    database_type = Column(_LONGTEXT, nullable=True)
    base_type = Column(String(255), nullable=False)
    effective_type = Column(String(255), nullable=True)
    coercion_strategy = Column(String(255), nullable=True)
    semantic_type = Column(String(255), nullable=True)
    semantic_type_source = Column(String(16), nullable=False, default="database")
    position = Column(Integer, nullable=False, default=0)
    database_position = Column(Integer, nullable=False, default=0)
    database_default = Column(_LONGTEXT, nullable=True)
    database_is_pk = Column(Integer, nullable=False, default=0)
    database_is_nullable = Column(Integer, nullable=True)
    database_is_generated = Column(Integer, nullable=True)
    database_required = Column(Integer, nullable=False, default=0)
    active = Column(Integer, nullable=False, default=1)
    visibility_type = Column(String(32), nullable=False, default="normal")
    preview_display = Column(Integer, nullable=False, default=1)
    has_field_values = Column(String(32), nullable=False, default="none")
    fingerprint_json = Column(_LONGTEXT, nullable=True)
    fingerprint_version = Column(Integer, nullable=False, default=0)
    fingerprint_status = Column(String(32), nullable=True)
    last_analyzed_at = Column(DateTime, nullable=True)
    data_sensitivity = Column(String(32), nullable=True)
    sensitivity_status = Column(String(16), nullable=False, default="unknown")
    sensitivity_classifier_version = Column(Integer, nullable=True)
    observed_generation = Column(BigInteger, nullable=False, default=0)
    deactivated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("table_id", "name", name="uq_metakb_field_identity"),
        Index("ix_metakb_field_active", "table_id", "active"),
        Index("ix_metakb_field_generation", "table_id", "observed_generation"),
        Index(
            "ix_metakb_field_fingerprint",
            "fingerprint_status",
            "fingerprint_version",
        ),
    )


class MetaKBRelationship(Base):
    """Foreign-key relationship (constraint-level; supports composite keys)."""

    __tablename__ = "metakb_relationships"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    database_id = Column(BigInteger, nullable=False)
    constraint_name = Column(String(255), nullable=False)
    source_table_id = Column(BigInteger, nullable=False)
    target_table_id = Column(BigInteger, nullable=False)
    active = Column(Integer, nullable=False, default=1)
    observed_generation = Column(BigInteger, nullable=False, default=0)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "database_id",
            "constraint_name",
            "source_table_id",
            "target_table_id",
            name="uq_metakb_relationship_identity",
        ),
        Index("ix_metakb_relationship_active", "database_id", "active"),
        Index(
            "ix_metakb_relationship_generation",
            "database_id",
            "observed_generation",
        ),
    )


class MetaKBRelationshipColumn(Base):
    """Ordered source/target field pair for a composite foreign key."""

    __tablename__ = "metakb_relationship_columns"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    relationship_id = Column(BigInteger, nullable=False)
    source_field_id = Column(BigInteger, nullable=False)
    target_field_id = Column(BigInteger, nullable=False)
    ordinal_position = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "relationship_id",
            "ordinal_position",
            name="uq_metakb_relationship_column_order",
        ),
        Index("ix_metakb_relationship_column_source", "source_field_id"),
        Index("ix_metakb_relationship_column_target", "target_field_id"),
    )


class MetaKBFieldValue(Base):
    """Cached distinct field values (Phase 1: value_type = 'full' only)."""

    __tablename__ = "metakb_field_values"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    field_id = Column(BigInteger, nullable=False)
    value_type = Column(String(32), nullable=False, default="full")
    values_json = Column(_LONGTEXT, nullable=False)
    human_readable_values_json = Column(_LONGTEXT, nullable=True)
    has_more_values = Column(Integer, nullable=False, default=0)
    last_used_at = Column(DateTime, nullable=True)
    values_hash = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "field_id",
            "value_type",
            name="uq_metakb_field_values_type",
        ),
        Index("ix_metakb_field_values_last_used", "last_used_at"),
    )


class MetaKBSyncRun(Base):
    """Durable sync run ledger (generation fencing, recovery, counters)."""

    __tablename__ = "metakb_sync_runs"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    run_key = Column(String(128), nullable=False)
    database_id = Column(BigInteger, nullable=False)
    company_code = Column(String(100), nullable=False)
    connection_id = Column(Integer, nullable=False)
    requested_mode = Column(String(32), nullable=False)
    generation = Column(BigInteger, nullable=False)
    status = Column(String(24), nullable=False, default="pending")
    current_phase = Column(String(32), nullable=True)
    attempt = Column(Integer, nullable=False, default=0)
    worker_id = Column(String(128), nullable=True)
    lock_token = Column(String(64), nullable=True)
    heartbeat_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    error_code = Column(String(64), nullable=True)
    error_safe = Column(String(512), nullable=True)
    counters_json = Column(_LONGTEXT, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("run_key", name="uq_metakb_sync_run_key"),
        Index("ix_metakb_sync_run_database_status", "database_id", "status"),
        Index("ix_metakb_sync_run_recovery", "status", "heartbeat_at"),
        {"sqlite_autoincrement": True},
    )


class MetaKBEventOutbox(Base):
    """Transactional lifecycle outbox (same commit as connection mutations)."""

    __tablename__ = "metakb_event_outbox"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    idempotency_key = Column(String(128), nullable=False)
    event_type = Column(String(64), nullable=False)
    company_code = Column(String(100), nullable=False)
    connection_id = Column(Integer, nullable=False)
    database_id = Column(BigInteger, nullable=True)
    payload_json = Column(_LONGTEXT, nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    locked_at = Column(DateTime, nullable=True)
    locked_by = Column(String(128), nullable=True)
    next_attempt_at = Column(DateTime, nullable=True)
    processed_at = Column(DateTime, nullable=True)
    last_error_safe = Column(String(512), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_metakb_outbox_idempotency"),
        Index("ix_metakb_outbox_claim", "status", "next_attempt_at", "created_at"),
        Index(
            "ix_metakb_outbox_connection_status",
            "company_code",
            "connection_id",
            "status",
            "created_at",
        ),
        {"sqlite_autoincrement": True},
    )


# =============================================================================
# Jev NL2SQL — compiled join graph snapshots (one row per connection)
# Referential integrity enforced in application code; no DB-level FK constraints.
# =============================================================================


class JevSchemaSnapshot(Base):
    __tablename__ = "jev_schema_snapshots"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    company_code = Column(String(100), nullable=False)
    connection_id = Column(Integer, nullable=False)
    dialect = Column(String(32), nullable=False)
    compiler_version = Column(String(64), nullable=False)
    catalog_fingerprint = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False)
    inclusion_enabled = Column(Integer, nullable=False, default=0)
    table_count = Column(Integer, nullable=False, default=0)
    edge_count = Column(Integer, nullable=False, default=0)
    unresolved_structural_count = Column(Integer, nullable=False, default=0)
    catalog_json = Column(_LONGTEXT, nullable=False)
    edges_json = Column(_LONGTEXT, nullable=False)
    error = Column(Text, nullable=True)
    built_at = Column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "company_code",
            "connection_id",
            name="uq_jev_snapshot_company_connection",
        ),
        Index("ix_jev_snapshot_status", "status"),
        Index(
            "ix_jev_snapshot_company_connection_status",
            "company_code",
            "connection_id",
            "status",
        ),
        {"sqlite_autoincrement": True},
    )
