"""
Pydantic Schemas

Consolidated Request/Response models for API validation.
"""

import json
import re
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Union

from config.settings import RefreshFrequency
from pydantic import BaseModel, Field, field_validator
from utils.feedback_sql import normalize_proposed_sql_entries


# =============================================================================
# Shared validators
# =============================================================================
def _validate_member_role_assignment(roles: Optional[List[str]]) -> Optional[List[str]]:
    if roles is None:
        return None

    cleaned_roles: List[str] = []
    seen_roles: set[str] = set()
    for role in roles:
        text = str(role).strip()
        if not text:
            continue
        normalized = text.lower()
        if normalized in seen_roles:
            continue
        cleaned_roles.append(normalized)
        seen_roles.add(normalized)
    return cleaned_roles


# =============================================================================
# Authentication
# =============================================================================
class LoginRequest(BaseModel):
    email: str = Field(..., description="User email address")
    password: str = Field(..., description="User password")
    subdomain: Optional[str] = Field(
        None, max_length=100, description="Company subdomain used for login"
    )


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    user: dict
    roles: List[str] = []  # RBAC: User roles, index 0 is primary
    sidebar_permissions: List[str] = []  # Allowed sidebar section keys
    can_give_feedback: bool = True  # Whether this user can submit AI feedback
    expires_in: int


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(..., description="Refresh JWT issued at login/rotation")


class TokenPairResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class LogoutResponse(BaseModel):
    message: str
    revoked: bool = True


# =============================================================================
# Users & Companies
# =============================================================================
class UserResponse(BaseModel):
    id: int
    user_id: str
    name: str
    email: str
    phone_number: Optional[str] = None
    company_id: str
    department_id: Optional[int] = None
    department_name: Optional[str] = None
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    user_type: int
    is_active: int
    avatar: Optional[str] = None
    company_logo_url: Optional[str] = None
    company_avatar_url: Optional[str] = None
    subdomain: Optional[str] = None
    email_domain: Optional[str] = None
    workspace_domain: Optional[str] = None
    workspace_url: Optional[str] = None
    login_url: Optional[str] = None
    subscription_tier_key: Optional[str] = None
    subscription_tier: Optional["SubscriptionTierResponse"] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    notification_email: Optional[Union[str, List[str]]] = None
    dashboard_refresh_frequency: Optional[str] = "manual"
    has_onboarded: bool = False
    roles: List[str] = Field(
        default_factory=list
    )  # RBAC: User roles, index 0 is primary
    sidebar_permissions: List[str] = []  # Allowed sidebar section keys
    can_give_feedback: bool = True  # Whether this user can submit AI feedback
    created_at: datetime
    updated_at: datetime
    connections: List[dict] = Field(default_factory=list)

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, user):
        """Custom from_orm to handle field name mapping and parse notification emails"""
        # Parse notification emails using the helper method
        # Note: 'user' is the ORM model instance which has get_notification_emails method
        notification_emails = user.get_notification_emails()

        # Return as array if multiple, string if single (for backward compatibility)
        if len(notification_emails) > 1:
            notification_email_value = notification_emails
        elif len(notification_emails) == 1:
            notification_email_value = notification_emails[0]
        else:
            notification_email_value = None

        return cls(
            id=user.id,
            user_id=user.user_id or f"USER_{user.id}",
            name=user.name or user.username,
            email=user.email or user.username,
            phone_number=user.phone_number,
            company_id=user.company_id or "00001",
            department_id=None,
            department_name=None,
            category_id=None,
            category_name=None,
            user_type=user.user_type or 0,
            is_active=user.is_active or 1,
            avatar=user.avatar or "/avatar.png",
            company_logo_url=None,
            company_avatar_url=None,
            subdomain=None,
            email_domain=None,
            workspace_domain=None,
            workspace_url=None,
            login_url=None,
            subscription_tier_key=None,
            subscription_tier=None,
            general_prompt=None,
            technical_prompt=None,
            notification_email=notification_email_value,
            dashboard_refresh_frequency=user.dashboard_refresh_frequency or "manual",
            roles=user.get_roles() if hasattr(user, "get_roles") else [],
            sidebar_permissions=user.get_sidebar_permissions()
            if hasattr(user, "get_sidebar_permissions")
            else [],
            can_give_feedback=bool(getattr(user, "can_give_feedback", 1)),
            created_at=user.created_at or datetime.now(),
            updated_at=user.updated_at or datetime.now(),
            has_onboarded=False,
        )


class CompanyCreate(BaseModel):
    code: Optional[str] = Field(
        None,
        max_length=50,
        description="Optional company code/identifier. If omitted, backend generates one from the company name.",
    )
    subdomain: Optional[str] = Field(
        None, max_length=100, description="Unique company subdomain"
    )
    name: str = Field(..., max_length=255, description="Company display name")
    industry_name: Optional[str] = Field(None, max_length=255)
    plan_key: Optional[str] = Field(None, max_length=50)
    subscription_tier_key: Optional[str] = Field(None, max_length=50)
    website: Optional[str] = Field(None, max_length=500)
    address: Optional[str] = Field(None, max_length=500)
    about_company: Optional[str] = None
    title: Optional[str] = Field(None, max_length=255)
    prompt: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None


class CompanyUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    subdomain: Optional[str] = Field(None, max_length=100)
    industry_name: Optional[str] = Field(None, max_length=255)
    plan_key: Optional[str] = Field(None, max_length=50)
    subscription_tier_key: Optional[str] = Field(None, max_length=50)
    website: Optional[str] = Field(None, max_length=500)
    address: Optional[str] = Field(None, max_length=500)
    about_company: Optional[str] = None
    title: Optional[str] = Field(None, max_length=255)
    prompt: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None


class CompanyResponse(BaseModel):
    id: int
    code: str
    subdomain: Optional[str] = None
    email_domain: Optional[str] = None
    workspace_domain: Optional[str] = None
    workspace_url: Optional[str] = None
    login_url: Optional[str] = None
    name: str
    member_count: int = 0
    industry_name: Optional[str] = None
    plan_key: Optional[str] = None
    subscription_tier_key: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    about_company: Optional[str] = None
    logo_url: Optional[str] = None
    knowledge_file_count: int = 0
    created_at: datetime

    class Config:
        from_attributes = True


class CompanyConfigFileResponse(BaseModel):
    id: int
    file_name: str
    file_url: str
    context_status: Optional[str] = None
    context_error: Optional[str] = None
    context_updated_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class CompanyIndustryResponse(BaseModel):
    id: int
    name: str
    code: str
    description: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    is_active: bool


class CompanyConfigResponse(BaseModel):
    company_code: str
    subdomain: Optional[str] = None
    email_domain: Optional[str] = None
    workspace_domain: Optional[str] = None
    workspace_url: Optional[str] = None
    login_url: Optional[str] = None
    company_name: Optional[str] = None
    title: Optional[str] = None
    prompt: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    industry: Optional[CompanyIndustryResponse] = None
    industry_name: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    about_company: Optional[str] = None
    plan_key: Optional[str] = None
    subscription_tier_key: Optional[str] = None
    subscription_tier: Optional["SubscriptionTierResponse"] = None
    logo_url: Optional[str] = None
    avatar_url: Optional[str] = None
    og_image_url: Optional[str] = None
    favicon_url: Optional[str] = None
    # Legacy single file fields retained for backward compatibility.
    config_file_url: Optional[str] = None
    config_file_context_status: Optional[str] = None
    config_file_context_error: Optional[str] = None
    config_file_context_updated_at: Optional[datetime] = None
    # New multi-file response.
    config_files: List[CompanyConfigFileResponse] = Field(default_factory=list)

    class Config:
        from_attributes = True


class CompanyConfigUpdateResponse(CompanyConfigResponse):
    """Same as CompanyConfigResponse (separate name for clarity)."""

    pass


class CompanyDetailResponse(CompanyResponse):
    title: Optional[str] = None
    prompt: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    industry: Optional[CompanyIndustryResponse] = None
    subscription_tier: Optional["SubscriptionTierResponse"] = None
    avatar_url: Optional[str] = None
    og_image_url: Optional[str] = None
    favicon_url: Optional[str] = None
    config_file_context_status: Optional[str] = None
    config_file_context_error: Optional[str] = None
    config_file_context_updated_at: Optional[datetime] = None
    config_files: List[CompanyConfigFileResponse] = Field(default_factory=list)


class CompanyAITextGenerationRequest(BaseModel):
    industry_name: str = Field(..., max_length=255)
    company_name: Optional[str] = Field(None, max_length=255)
    website: Optional[str] = Field(None, max_length=500)
    address: Optional[str] = Field(None, max_length=500)
    about_company: Optional[str] = None


class CompanyAITextGenerationResponse(BaseModel):
    industry_name: str
    about_company: str
    general_prompt: str
    technical_prompt: str


class SubscriptionTierResponse(BaseModel):
    key: str
    label: str
    description: str
    monthly_price: int
    features: List[str] = Field(default_factory=list)


class OrganizationOnboardingResponse(BaseModel):
    company_code: str
    subdomain: Optional[str] = None
    email_domain: Optional[str] = None
    workspace_domain: Optional[str] = None
    workspace_url: Optional[str] = None
    login_url: Optional[str] = None
    company_name: str
    primary_admin_user_id: int
    primary_admin_email: str
    onboarding_status: str
    organization_description: Optional[str] = None
    about_company: Optional[str] = None
    subscription_tier_key: str
    plan_key: str
    subscription_tier: SubscriptionTierResponse
    industry_name: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    credentials_email_sent: bool = False
    credentials_email_status: Optional[str] = None
    credentials_email_error: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    config_file_context_status: Optional[str] = None
    config_files: List[CompanyConfigFileResponse] = Field(default_factory=list)


class AdminOrganizationProfileResponse(BaseModel):
    company_code: str
    subdomain: Optional[str] = None
    email_domain: Optional[str] = None
    workspace_domain: Optional[str] = None
    workspace_url: Optional[str] = None
    login_url: Optional[str] = None
    company_name: Optional[str] = None
    organization_description: Optional[str] = None
    onboarding_status: Optional[str] = None
    subscription_tier_key: str
    subscription_tier: SubscriptionTierResponse
    available_subscription_tiers: List[SubscriptionTierResponse] = Field(
        default_factory=list
    )
    primary_admin_email: Optional[str] = None
    welcome_email_sent_at: Optional[datetime] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    resolved_general_prompt: Optional[str] = None
    resolved_technical_prompt: Optional[str] = None
    resolved_prompt_source: Optional[str] = None
    industry: Optional[CompanyIndustryResponse] = None
    config_file_context_status: Optional[str] = None
    config_files: List[CompanyConfigFileResponse] = Field(default_factory=list)


class RuntimeSettingDefinitionResponse(BaseModel):
    key: str
    label: str
    category: str
    value_type: str
    is_secret: bool
    configured: bool
    value: Optional[Any] = None
    masked_value: Optional[str] = None
    description: Optional[str] = None


class RuntimeSettingsResponse(BaseModel):
    settings: List[RuntimeSettingDefinitionResponse] = Field(default_factory=list)


class SubdomainAvailabilityResponse(BaseModel):
    subdomain: str
    normalized_subdomain: str
    available: bool
    reserved: bool = False
    workspace_domain: Optional[str] = None
    workspace_url: Optional[str] = None
    login_url: Optional[str] = None
    suggestion: Optional[str] = None
    reason: Optional[str] = None


class WorkspaceResolutionResponse(BaseModel):
    found: bool
    reserved: bool = False
    environment: str
    company_code: Optional[str] = None
    company_name: Optional[str] = None
    subdomain: Optional[str] = None
    email_domain: Optional[str] = None
    workspace_domain: Optional[str] = None
    workspace_url: Optional[str] = None
    login_url: Optional[str] = None
    company_logo_url: Optional[str] = None
    company_avatar_url: Optional[str] = None
    reason: Optional[str] = None


class RuntimeSettingUpdateItem(BaseModel):
    key: str = Field(..., description="Supported runtime setting key.")
    value: Optional[Any] = Field(
        None,
        description="New runtime setting value. Use null with clear=true to remove.",
    )
    clear: bool = Field(
        False, description="When true, removes the setting from storage."
    )


class RuntimeSettingsUpdateRequest(BaseModel):
    settings: List[RuntimeSettingUpdateItem] = Field(default_factory=list)


# =============================================================================
# Generic Tasks
# =============================================================================
class TaskStatus(str, Enum):
    DRAFT = "draft"
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    COMPLETED = "completed"
    CANCELED = "canceled"


class TaskPriority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


class TaskApprovalState(str, Enum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class TaskEventType(str, Enum):
    CREATED = "created"
    UPDATED = "updated"
    STATUS_CHANGED = "status_changed"
    COMMENTED = "commented"
    APPROVAL_CHANGED = "approval_changed"
    ASSIGNED = "assigned"


class TaskActorSummary(BaseModel):
    user_id: Optional[int] = None
    name: Optional[str] = None
    email: Optional[str] = None


class TaskActivityResponse(BaseModel):
    id: int
    task_id: int
    company_code: str
    actor: Optional[TaskActorSummary] = None
    event_type: TaskEventType
    note: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class TaskCreateRequest(BaseModel):
    title: str = Field(..., max_length=255)
    description: Optional[str] = None
    task_type: str = Field(..., max_length=100)
    priority: TaskPriority = TaskPriority.MEDIUM
    approval_state: TaskApprovalState = TaskApprovalState.NOT_REQUIRED
    category_id: Optional[int] = None
    department_id: Optional[int] = None
    assignee_user_id: Optional[int] = None
    source_type: Optional[str] = Field(default=None, max_length=100)
    source_id: Optional[str] = Field(default=None, max_length=100)
    context: Dict[str, Any] = Field(default_factory=dict)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    tags: List[str] = Field(default_factory=list)
    due_at: Optional[datetime] = None

    @field_validator("title", "task_type")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Field cannot be empty")
        return normalized


class TaskUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = None
    task_type: Optional[str] = Field(default=None, max_length=100)
    priority: Optional[TaskPriority] = None
    approval_state: Optional[TaskApprovalState] = None
    category_id: Optional[int] = None
    department_id: Optional[int] = None
    assignee_user_id: Optional[int] = None
    source_type: Optional[str] = Field(default=None, max_length=100)
    source_id: Optional[str] = Field(default=None, max_length=100)
    context: Optional[Dict[str, Any]] = None
    metadata: Optional[Dict[str, Any]] = None
    result: Optional[Dict[str, Any]] = None
    tags: Optional[List[str]] = None
    due_at: Optional[datetime] = None

    @field_validator("title", "task_type", "source_type", "source_id")
    @classmethod
    def normalize_optional_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Field cannot be empty")
        return normalized


class TaskStatusTransitionRequest(BaseModel):
    status: TaskStatus
    note: Optional[str] = None
    approval_state: Optional[TaskApprovalState] = None
    result: Optional[Dict[str, Any]] = None


class TaskActivityCreateRequest(BaseModel):
    event_type: TaskEventType = TaskEventType.COMMENTED
    note: str = Field(..., max_length=2000)
    payload: Dict[str, Any] = Field(default_factory=dict)


class TaskResponse(BaseModel):
    id: int
    task_key: str
    company_code: str
    title: str
    description: Optional[str] = None
    task_type: str
    status: TaskStatus
    priority: TaskPriority
    approval_state: TaskApprovalState
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    department_id: Optional[int] = None
    department_name: Optional[str] = None
    assignee: Optional[TaskActorSummary] = None
    created_by: Optional[TaskActorSummary] = None
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    context: Dict[str, Any] = Field(default_factory=dict)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    result: Dict[str, Any] = Field(default_factory=dict)
    tags: List[str] = Field(default_factory=list)
    due_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class TaskListResponse(BaseModel):
    tasks: List[TaskResponse] = Field(default_factory=list)
    total: int
    page: int
    pages: int


class AgentPipelineStage(str, Enum):
    PLAN = "plan"
    EXECUTE = "execute"
    VALIDATE = "validate"
    REPAIR = "repair"
    MEMORY = "memory"
    NOTIFY = "notify"


class AgentRunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_REVIEW = "waiting_for_review"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class AgentPipelineStepStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    BLOCKED = "blocked"


class AgentRunPriority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


class AgentRunCreateRequest(BaseModel):
    surface_type: str = Field(default="chat", max_length=50)
    pipeline_key: str = Field(default="default", max_length=100)
    priority: AgentRunPriority = AgentRunPriority.MEDIUM
    initial_stage: AgentPipelineStage = AgentPipelineStage.PLAN
    connection_id: Optional[int] = None
    source_type: Optional[str] = Field(default=None, max_length=100)
    source_id: Optional[str] = Field(default=None, max_length=100)
    prompt: Optional[str] = None
    input: Dict[str, Any] = Field(default_factory=dict)
    context: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("surface_type", "pipeline_key", "source_type", "source_id")
    @classmethod
    def normalize_optional_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Field cannot be empty")
        return normalized


class AgentRunDispatchResponse(BaseModel):
    status: str
    run_id: int
    step_id: int
    stage_key: AgentPipelineStage
    queue_name: str


class AgentPipelineStepResponse(BaseModel):
    id: int
    run_id: int
    company_code: str
    step_key: str
    stage_key: AgentPipelineStage
    queue_name: str
    status: AgentPipelineStepStatus
    step_order: int
    attempt_count: int
    max_attempts: int
    blocking_task_id: Optional[int] = None
    input: Dict[str, Any] = Field(default_factory=dict)
    result: Dict[str, Any] = Field(default_factory=dict)
    error: Dict[str, Any] = Field(default_factory=dict)
    scheduled_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class AgentPipelineEventResponse(BaseModel):
    id: int
    run_id: int
    step_id: Optional[int] = None
    company_code: str
    actor_type: str
    actor: Optional[TaskActorSummary] = None
    event_type: str
    message: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class AgentRunSummaryResponse(BaseModel):
    id: int
    company_code: str
    requested_by: Optional[TaskActorSummary] = None
    connection_id: Optional[int] = None
    surface_type: str
    pipeline_key: str
    status: AgentRunStatus
    current_stage: Optional[AgentPipelineStage] = None
    priority: AgentRunPriority
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    prompt: Optional[str] = None
    input: Dict[str, Any] = Field(default_factory=dict)
    context: Dict[str, Any] = Field(default_factory=dict)
    output: Dict[str, Any] = Field(default_factory=dict)
    error: Dict[str, Any] = Field(default_factory=dict)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class AgentRunResponse(AgentRunSummaryResponse):
    steps: List[AgentPipelineStepResponse] = Field(default_factory=list)
    events: List[AgentPipelineEventResponse] = Field(default_factory=list)


class AgentRunListResponse(BaseModel):
    runs: List[AgentRunSummaryResponse] = Field(default_factory=list)
    total: int
    page: int
    pages: int


class UserSettingsUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    dashboard_refresh_frequency: Optional[str] = None
    notification_email: Optional[Union[str, List[str]]] = None

    @field_validator("notification_email")
    @classmethod
    def validate_notification_emails(cls, v):
        """Validate email format(s) and enforce maximum limit"""
        if v is None:
            return None

        # Convert single string to list for uniform processing
        emails = [v] if isinstance(v, str) else v

        # Validate each email
        valid_emails = []
        for email in emails:
            email = email.strip().lower()
            # Basic email validation
            if email and "@" in email and "." in email.split("@")[1]:
                valid_emails.append(email)

        # Limit to 5 emails maximum
        if len(valid_emails) > 5:
            raise ValueError("Maximum 5 notification emails allowed")

        return valid_emails if valid_emails else None


# =============================================================================
# Persona Development
# =============================================================================
PERSONA_CODE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class WorkCategoryBase(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    code: str = Field(..., min_length=2, max_length=100)
    description: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not PERSONA_CODE_PATTERN.match(normalized):
            raise ValueError(
                "Code must use lowercase letters, numbers, hyphen, or underscore"
            )
        return normalized


class WorkCategoryCreate(WorkCategoryBase):
    pass


class WorkCategoryUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    code: Optional[str] = Field(default=None, min_length=2, max_length=100)
    description: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    is_active: Optional[bool] = None

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        normalized = value.strip().lower()
        if not PERSONA_CODE_PATTERN.match(normalized):
            raise ValueError(
                "Code must use lowercase letters, numbers, hyphen, or underscore"
            )
        return normalized


class CategoryFileResponse(BaseModel):
    id: int
    file_name: str
    file_url: str
    context_status: Optional[str] = None
    context_error: Optional[str] = None
    context_updated_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class WorkCategoryResponse(WorkCategoryBase):
    id: int
    company_code: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
    files: List[CategoryFileResponse] = Field(default_factory=list)

    class Config:
        from_attributes = True


class WorkDepartmentBase(BaseModel):
    category_id: int
    name: str = Field(..., min_length=2, max_length=100)
    code: str = Field(..., min_length=2, max_length=100)
    description: Optional[str] = None

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not PERSONA_CODE_PATTERN.match(normalized):
            raise ValueError(
                "Code must use lowercase letters, numbers, hyphen, or underscore"
            )
        return normalized


class WorkDepartmentCreate(WorkDepartmentBase):
    pass


class WorkDepartmentUpdate(BaseModel):
    category_id: Optional[int] = None
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    code: Optional[str] = Field(default=None, min_length=2, max_length=100)
    description: Optional[str] = None
    is_active: Optional[bool] = None

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        normalized = value.strip().lower()
        if not PERSONA_CODE_PATTERN.match(normalized):
            raise ValueError(
                "Code must use lowercase letters, numbers, hyphen, or underscore"
            )
        return normalized


class WorkDepartmentResponse(BaseModel):
    id: int
    company_code: str
    category_id: int
    category_name: Optional[str] = None
    name: str
    code: str
    description: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class PersonaBehaviorPayload(BaseModel):
    responsibilities: List[str] = Field(default_factory=list)
    mindset: List[str] = Field(default_factory=list)
    success_criteria: List[str] = Field(default_factory=list)
    communication_style: List[str] = Field(default_factory=list)
    workflows: List[str] = Field(default_factory=list)
    tooling: List[str] = Field(default_factory=list)
    proactive_behaviors: List[str] = Field(default_factory=list)
    escalation_rules: List[str] = Field(default_factory=list)
    notes: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class PersonaPolicyPayload(BaseModel):
    allowed_tool_keys: List[str] = Field(default_factory=list)
    blocked_tool_keys: List[str] = Field(default_factory=list)
    approval_required_actions: List[str] = Field(default_factory=list)
    blocked_actions: List[str] = Field(default_factory=list)
    memory_scope_rules: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class PersonaVersionCreateRequest(BaseModel):
    version_label: Optional[str] = Field(default=None, max_length=100)
    summary: Optional[str] = None
    behavior: PersonaBehaviorPayload = Field(default_factory=PersonaBehaviorPayload)
    tool_policy: PersonaPolicyPayload = Field(default_factory=PersonaPolicyPayload)
    approval_policy: PersonaPolicyPayload = Field(default_factory=PersonaPolicyPayload)
    memory_policy: PersonaPolicyPayload = Field(default_factory=PersonaPolicyPayload)
    change_note: Optional[str] = None
    activate: bool = False


class PersonaVersionResponse(BaseModel):
    id: int
    company_code: str
    scope_type: Literal["category", "department"]
    category_id: Optional[int] = None
    department_id: Optional[int] = None
    version_number: int
    version_label: Optional[str] = None
    status: str
    is_active: bool
    summary: Optional[str] = None
    behavior: Dict[str, Any] = Field(default_factory=dict)
    tool_policy: Dict[str, Any] = Field(default_factory=dict)
    approval_policy: Dict[str, Any] = Field(default_factory=dict)
    memory_policy: Dict[str, Any] = Field(default_factory=dict)
    change_note: Optional[str] = None
    created_by_user_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime
    activated_at: Optional[datetime] = None


class UserPersonaPreferenceUpdate(BaseModel):
    preferred_department_id: Optional[int] = None
    preferred_tone: Optional[str] = Field(default=None, max_length=100)
    approval_strictness: Optional[Literal["lenient", "balanced", "strict"]] = None
    output_format: Optional[str] = Field(default=None, max_length=100)
    communication_style: Optional[str] = Field(default=None, max_length=100)
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    preferences: Dict[str, Any] = Field(default_factory=dict)


class UserPersonaPreferenceResponse(BaseModel):
    user_id: int
    company_code: str
    preferred_department_id: Optional[int] = None
    preferred_tone: Optional[str] = None
    approval_strictness: Optional[str] = None
    output_format: Optional[str] = None
    communication_style: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None
    preferences: Dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class OrganizationPersonaContextResponse(BaseModel):
    company_code: str
    company_name: Optional[str] = None
    title: Optional[str] = None
    prompt: Optional[str] = None
    general_prompt: Optional[str] = None
    technical_prompt: Optional[str] = None


class PersonaRuntimeResolutionResponse(BaseModel):
    organization: OrganizationPersonaContextResponse
    category: Optional[WorkCategoryResponse] = None
    department: Optional[WorkDepartmentResponse] = None
    active_category_persona: Optional[PersonaVersionResponse] = None
    active_department_persona: Optional[PersonaVersionResponse] = None
    user_preference: Optional[UserPersonaPreferenceResponse] = None
    resolved_behavior: Dict[str, Any] = Field(default_factory=dict)
    resolved_tool_policy: Dict[str, Any] = Field(default_factory=dict)
    resolved_approval_policy: Dict[str, Any] = Field(default_factory=dict)
    resolved_memory_policy: Dict[str, Any] = Field(default_factory=dict)
    resolution_order: List[str] = Field(default_factory=list)


# =============================================================================
# RBAC & Members
# =============================================================================
class UpdateUserRolesRequest(BaseModel):
    """Request to update a user's roles (Admin only)"""

    roles: List[str] = Field(..., description="List of roles, index 0 is primary")

    _validate_roles = field_validator("roles")(_validate_member_role_assignment)


class UpdateDashboardPermissionsRequest(BaseModel):
    """Request to update dashboard visibility by roles (Owner/Admin only)"""

    visible_roles: List[str] = Field(
        default_factory=list,
        description="Roles that can see this dashboard, e.g. ['sales', 'marketing']",
    )
    is_public: bool = False


class CreateMemberRequest(BaseModel):
    """Admin endpoint to create a new user/member"""

    email: str = Field(..., description="Member email (also used as username)")
    password: str = Field(
        ..., min_length=6, description="Initial password (min 6 chars)"
    )
    name: Optional[str] = Field(None, description="Display name")
    roles: List[str] = Field(default=["viewer"], description="List of roles to assign")
    dashboard_permissions: Dict[int, str] = Field(
        default_factory=dict,
        description="Dashboard ID -> permission mapping (read/edit/delete)",
    )
    sidebar_permissions: Optional[List[str]] = Field(
        default=None,
        description="Allowed sidebar sections. None = all access. e.g. ['chat', 'dashboards', 'reports']",
    )
    department_id: Optional[int] = Field(
        default=None, description="Assigned department ID for persona/runtime context"
    )
    can_give_feedback: bool = Field(
        default=True, description="Whether this member can submit AI feedback"
    )

    _validate_roles = field_validator("roles")(_validate_member_role_assignment)


class UpdateMemberRequest(BaseModel):
    """Update an existing member"""

    name: Optional[str] = None
    roles: Optional[List[str]] = None
    is_active: Optional[int] = None  # 1 = active, 0 = inactive
    dashboard_permissions: Optional[Dict[int, str]] = None
    sidebar_permissions: Optional[List[str]] = Field(
        default=None,
        description="Allowed sidebar sections. e.g. ['chat', 'dashboards', 'reports']",
    )
    department_id: Optional[int] = Field(
        default=None,
        description="Assigned department ID for persona/runtime context. Send null to clear assignment.",
    )
    can_give_feedback: Optional[bool] = Field(
        default=None, description="Toggle AI feedback permission for this member"
    )

    _validate_roles = field_validator("roles")(_validate_member_role_assignment)


class BulkUpdateMemberRequest(UpdateMemberRequest):
    """Bulk update multiple members with the same changes."""

    member_ids: List[int] = Field(..., min_length=1, description="List of member IDs to update")


class BulkDeleteMemberRequest(BaseModel):
    """Bulk soft-delete (deactivate) multiple members."""

    member_ids: List[int] = Field(..., min_length=1, description="List of member IDs to deactivate")


class SuperadminUpdateMemberRequest(BaseModel):
    """Superadmin profile + access update for an existing company user."""

    email: Optional[str] = Field(None, description="User email (also used as username)")
    password: Optional[str] = Field(
        None, min_length=6, description="Optional password reset (min 6 chars)"
    )
    name: Optional[str] = Field(None, description="Display name")
    phone_number: Optional[str] = Field(
        None, description="Phone number. Send null to clear."
    )
    notification_email: Optional[Union[str, List[str]]] = Field(
        None,
        description="Single notification email or list of emails. Send null to clear.",
    )
    roles: Optional[List[str]] = None
    is_active: Optional[int] = None  # 1 = active, 0 = inactive
    dashboard_permissions: Optional[Dict[int, str]] = None
    sidebar_permissions: Optional[List[str]] = Field(
        default=None,
        description="Allowed sidebar sections. e.g. ['chat', 'dashboards', 'reports']",
    )
    department_id: Optional[int] = Field(
        default=None,
        description="Assigned department ID for persona/runtime context. Send null to clear assignment.",
    )
    can_give_feedback: Optional[bool] = Field(
        default=None, description="Toggle AI feedback permission for this member"
    )

    _validate_roles = field_validator("roles")(_validate_member_role_assignment)

    @field_validator("notification_email")
    @classmethod
    def validate_notification_emails(cls, v):
        if v is None:
            return None

        emails = [v] if isinstance(v, str) else v
        valid_emails = []
        for email in emails:
            email = email.strip().lower()
            if email and "@" in email and "." in email.split("@")[1]:
                valid_emails.append(email)

        if len(valid_emails) > 5:
            raise ValueError("Maximum 5 notification emails allowed")

        return valid_emails if valid_emails else None


class CreateRoleRequest(BaseModel):
    """Create a custom role scoped to a company."""

    name: str = Field(
        ...,
        min_length=2,
        max_length=50,
        description="Role name (lowercase, alphanumeric)",
    )
    company_code: Optional[str] = Field(
        default=None,
        description="Target company code (required for superadmin when creating tenant roles)",
    )


class MemberDashboardPermission(BaseModel):
    """Single dashboard permission for a member"""

    dashboard_id: int
    dashboard_name: str
    permission: str  # read/edit/delete


class UpdateSidebarPermissionsRequest(BaseModel):
    """Update a user's sidebar section permissions"""

    sidebar_permissions: List[str] = Field(
        ...,
        description="List of sidebar section keys to allow. e.g. ['chat', 'dashboards']",
    )


class MemberResponse(BaseModel):
    """Full member info for admin view"""

    id: int
    email: str
    name: Optional[str] = None
    department_id: Optional[int] = None
    department_name: Optional[str] = None
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    roles: List[str]
    status: str  # "active" or "inactive"
    dashboard_permissions: List[MemberDashboardPermission] = []
    permission_count: int = 0
    sidebar_permissions: List[str] = []  # Allowed sidebar section keys
    can_give_feedback: bool = True  # Whether this member can submit AI feedback
    created_at: datetime


class RoleResponse(BaseModel):
    """Available role in the system"""

    name: str
    is_system: bool  # True for admin/viewer
    member_count: int = 0


class DashboardPermissionOption(BaseModel):
    """Dashboard available for permission assignment"""

    id: int
    name: str
    description: Optional[str] = None
    current_permission: Optional[str] = (
        None  # 'read', 'edit', 'delete', or None (unchecked)
    )


# =============================================================================
# Connections
# =============================================================================
class ConnectionInfoBase(BaseModel):
    type: str = Field(
        ..., description="Database type (e.g., postgresql, mysql, mongodb)"
    )
    connectionName: str = Field(..., max_length=255)
    document_filename: Optional[str] = Field(default=None, max_length=255)
    host: str = Field(..., max_length=1024)
    port: str = Field(..., description="Port as string, will be converted to int")
    database: str = Field(..., max_length=1024)
    username: str = Field(..., max_length=255)
    schemaName: Optional[str] = Field(default=None, max_length=255)
    ssl_mode: Optional[str] = Field(
        default="prefer",
        description="TLS/SSL mode: disable, prefer, require, verify-ca, verify-full",
    )
    is_read_only: Optional[bool] = Field(
        default=True,
        description="Enforce database session-level read-only mode",
    )
    statement_timeout_ms: Optional[int] = Field(
        default=30000,
        description="Database query execution timeout in milliseconds (0 = no timeout)",
    )
    role_permissions: List[str] = Field(
        default_factory=list, description="Roles that can access this connection"
    )
    visibility: Literal["personal", "company_shared"] = Field(
        default="personal",
        description="personal = owner-only unless explicitly shared; company_shared = all company members get read",
    )


class ConnectionInfoCreate(ConnectionInfoBase):
    password: str


class UpdateConnectionPermissionsRequest(BaseModel):
    """Request to update connection sharing (owner or same-company admin)."""

    role_permissions: List[str] = Field(
        default_factory=list,
        description="Roles that can access this connection, e.g. ['sales', 'marketing']",
    )
    visibility: Literal["personal", "company_shared"] = "personal"
    user_permissions: Dict[int, str] = Field(
        default_factory=dict,
        description="Per-user grants, e.g. {123: 'read', 456: 'edit'}",
    )


class ConnectionScheduleRequest(BaseModel):
    frequency: RefreshFrequency


class ConnectionRefreshPauseRequest(BaseModel):
    reason: Optional[str] = Field(
        default="Refresh paused by administrator",
        max_length=255,
        description="User-safe pause reason (no credentials or driver text).",
    )


class ConnectionHealthResponse(BaseModel):
    connection_id: int
    company_code: Optional[str] = None
    health_status: str
    is_connected: bool
    last_health_checked_at: Optional[datetime] = None
    last_health_success_at: Optional[datetime] = None
    consecutive_refresh_failures: int = 0
    next_refresh_retry_at: Optional[datetime] = None
    paused_reason_code: Optional[str] = None
    paused_reason_safe: Optional[str] = None
    allowed_actions: List[str] = Field(default_factory=list)
    health_version: int = 0


class ConnectionHealthTestResponse(BaseModel):
    success: bool
    message: str
    health: ConnectionHealthResponse


class ConnectionInfo(ConnectionInfoBase):
    id: int
    user_id: int
    isConnected: int = 0

    class Config:
        from_attributes = True


class ConnectionResponse(BaseModel):
    id: int
    type: str
    connectionName: str
    host: str
    port: str
    database: str
    username: str
    user_id: int
    isConnected: int
    schema_name: Optional[str] = None
    ssl_mode: Optional[str] = "prefer"
    is_read_only: Optional[bool] = True
    statement_timeout_ms: Optional[int] = 30000
    company_code: Optional[str] = None
    visibility: str = "personal"
    role_permissions: List[str] = []
    permission: Optional[str] = None  # 'read' or 'delete'
    is_shared: bool = False
    last_kb_run_id: Optional[str] = None
    ingest_job_id: Optional[str] = None
    ingest_status: Optional[str] = None
    ingest_percent: Optional[int] = None
    ingest_step: Optional[str] = None
    chunk_count: Optional[int] = None
    error: Optional[str] = None
    # Present when type == "group" (synthetic row from connection-groups).
    status: Optional[str] = None
    members: Optional[List[Dict[str, Any]]] = None

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(
        cls,
        db_obj,
        permission: Optional[str] = None,
        *,
        is_shared: bool = False,
        last_kb_run_id: Optional[str] = None,
    ):
        raw_read_only = getattr(db_obj, "is_read_only", 1)
        if raw_read_only is None:
            raw_read_only = 1
        raw_timeout = getattr(db_obj, "statement_timeout_ms", 30000)
        if raw_timeout is None:
            raw_timeout = 30000

        return cls(
            id=db_obj.id,
            type=db_obj.type,
            connectionName=db_obj.connection_name,
            host=db_obj.host,
            port=str(db_obj.port),
            schema_name=getattr(db_obj, "schema_name", None),
            ssl_mode=getattr(db_obj, "ssl_mode", None) or "prefer",
            is_read_only=bool(raw_read_only),
            statement_timeout_ms=int(raw_timeout),
            database=db_obj.database,
            username=db_obj.username,
            user_id=db_obj.user_id,
            isConnected=db_obj.isConnected,
            company_code=getattr(db_obj, "company_code", None),
            visibility=getattr(db_obj, "visibility", None) or "personal",
            role_permissions=db_obj.get_role_permissions()
            if hasattr(db_obj, "get_role_permissions")
            else [],
            permission=permission,
            is_shared=is_shared,
            last_kb_run_id=last_kb_run_id,
            ingest_job_id=getattr(db_obj, "ingest_job_id", None),
            ingest_status=getattr(db_obj, "ingest_status", None),
            ingest_percent=getattr(db_obj, "ingest_percent", None),
            ingest_step=getattr(db_obj, "ingest_step", None),
            chunk_count=getattr(db_obj, "chunk_count", None),
            error=getattr(db_obj, "ingest_error", None),
        )


class DocumentIngestFileStatus(BaseModel):
    filename: str
    status: str
    percent: int = 0
    step: Optional[str] = None
    chunk_count: Optional[int] = None
    request_id: Optional[str] = None
    error: Optional[str] = None
    timing: Optional[Dict[str, Any]] = None
    ingest_job_id: Optional[str] = None
    pages_count: Optional[int] = None
    completed_pages: Optional[int] = None
    created_at: Optional[str] = None
    completed_at: Optional[str] = None
    # Liveness stamps (processing jobs only) so the UI never anchors a timer on a client clock.
    updated_at: Optional[str] = None
    step_started_at: Optional[str] = None
    elapsed_seconds: Optional[int] = None
    stall_seconds: Optional[int] = None


class DocumentIngestStatusResponse(BaseModel):
    connection_id: int
    filename: str
    status: str
    percent: int = 0
    step: Optional[str] = None
    chunk_count: Optional[int] = None
    request_id: Optional[str] = None
    error: Optional[str] = None
    timing: Optional[Dict[str, Any]] = None
    ingest_job_id: Optional[str] = None
    pages_count: Optional[int] = None
    completed_pages: Optional[int] = None
    created_at: Optional[str] = None
    completed_at: Optional[str] = None
    # Liveness stamps (processing jobs only) so the UI never anchors a timer on a client clock.
    updated_at: Optional[str] = None
    step_started_at: Optional[str] = None
    elapsed_seconds: Optional[int] = None
    stall_seconds: Optional[int] = None
    files: List[DocumentIngestFileStatus] = Field(default_factory=list)


class DocumentConnectionAnswerRequest(BaseModel):
    query: str
    top_k: int = Field(default=5, ge=1, le=50)
    mode: Literal["bm25", "dense", "hybrid"] = "bm25"
    min_score: Optional[float] = None
    generator: Literal["extractive", "llm"] = "llm"
    detail_level: Literal["concise", "standard", "elaborate"] = "standard"
    prior_answer: Optional[str] = None
    prior_chunk_ids: Optional[List[str]] = None
    replace_assistant_message_id: Optional[int] = None
    session_id: Optional[str] = None


class DocumentConnectionAnswerHit(BaseModel):
    rank: Optional[int] = None
    score: Optional[float] = None
    # Whether `score` is a calibrated probability. False for BM25/RRF, which
    # are relevance metrics: a BM25 score of 0.0 is a weak match, not "0%".
    score_is_probability: bool = False
    chunk_id: Optional[str] = None
    filename: Optional[str] = None
    # The ingest job this passage came from. One connection can hold several
    # documents, so this -- not the chat's connection -- identifies the
    # document a citation points at. Pydantic drops undeclared keys, so a
    # multi-document answer lost the document identity entirely and every
    # citation resolved to the chat's connection.
    job_id: Optional[str] = None
    # The connection that holds the document this passage came from.
    connection_id: Optional[int] = None
    citation: str = ""
    page_start: Optional[int] = None
    page_end: Optional[int] = None
    heading_text: str = ""
    text_preview: str = ""
    requested_mode: Optional[str] = None
    effective_mode: Optional[str] = None
    table_cell_citations: List[str] = Field(default_factory=list)
    # Stored geometry (bbox + per-block spans) for exact passage highlighting.
    # Empty when the parser recorded no boxes — never synthesised here.
    block_ids: List[str] = Field(default_factory=list)
    passages: List[dict] = Field(default_factory=list)


class DocumentConnectionAnswerFigure(BaseModel):
    """One figure shown alongside an answer.

    The image is served by an authenticated endpoint, so the client fetches
    it with the same credentials it uses for the document -- the URL alone
    carries no access token.
    """

    figure_id: str
    page_number: Optional[int] = None
    page_start: Optional[int] = None
    page_end: Optional[int] = None
    kind: str = "vector"
    source: str = ""
    caption: str = ""
    heading: str = ""
    description: str = ""
    url: str = ""
    job_id: Optional[str] = None
    connection_id: Optional[int] = None
    filename: Optional[str] = None


class DocumentConnectionAnswerResponse(BaseModel):
    connection_id: int
    session_id: Optional[int] = None
    assistant_message_id: Optional[int] = None
    job_id: Optional[str] = None
    filename: Optional[str] = None
    ingest_status: Optional[str] = None
    query: str
    answer: str
    content: Optional[str] = None
    response_type: str = "answer"
    citations: List[str] = Field(default_factory=list)
    # Structured citations, in the SAME order as the rendered Sources list.
    #
    # The client resolves an inline `[PDF + N]` marker by indexing into the
    # Sources list. `citations` above is a list of label strings, so the
    # client could only recover the label -- not the page, the score, the
    # chunk id or the stored geometry. It then fell back to parsing the
    # label, and a marker could bind to the wrong entry.
    #
    # This list is the authoritative one: index N here is what `[PDF + N]`
    # refers to.
    citation_details: List[DocumentConnectionAnswerHit] = Field(default_factory=list)
    table_cell_citations: List[str] = Field(default_factory=list)
    chunk_ids: List[str] = Field(default_factory=list)
    requested_mode: Optional[str] = None
    effective_mode: Optional[str] = None
    generator: Optional[str] = None
    top_k: Optional[int] = None
    min_score: Optional[float] = None
    top_score: Optional[float] = None
    abstained: bool = False
    citation_policy: Optional[str] = None
    hits: List[DocumentConnectionAnswerHit] = Field(default_factory=list)
    answered_at: Optional[str] = None
    request_id: Optional[str] = None
    answer_meta: dict = Field(default_factory=dict)
    job_ids: List[str] = Field(default_factory=list)
    documents: List[Dict[str, Any]] = Field(default_factory=list)
    # The figures from the cited documents that are relevant to this answer.
    # The chat renders these as images next to the answer text, which is how
    # "show me the architecture diagram" actually shows a diagram.
    figures: List[DocumentConnectionAnswerFigure] = Field(default_factory=list)
    # The next questions the reader could ask about these documents.
    # A document answer that leaves the reader with nothing to click reads
    # like a search result; these are what make it a helper.
    follow_ups: List[Dict[str, Any]] = Field(default_factory=list)


# =============================================================================
# Charts & Data
# =============================================================================
class ChartSaveRequest(BaseModel):
    name: str = Field(..., description="Name for the chart")
    chart_type: str = Field(
        ..., description="Type of chart (pie, bar, line, table, metric)"
    )
    x_axis: str = Field(None, description="X-axis column name")
    y_axis: str = Field(None, description="Y-axis column name")
    data: list = Field(..., description="Chart data array")
    table_name: str = Field(None, description="Source table name")


class ChartResponse(BaseModel):
    id: int
    title: Optional[str] = None
    chart_type: str
    chart_data: dict
    table_name: Optional[str] = None
    user_id: int
    connection_id: Optional[int] = None
    prompt: Optional[str] = None
    sql_query: Optional[str] = None
    created_at: Optional[str] = None

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, obj):
        # Convert chart_data from JSON string to dict if it exists
        if hasattr(obj, "chart_data") and obj.chart_data:
            try:
                if isinstance(obj.chart_data, str):
                    chart_data = json.loads(obj.chart_data)
                else:
                    chart_data = obj.chart_data
            except (json.JSONDecodeError, TypeError):
                chart_data = {}
        else:
            chart_data = {}

        created_at = str(obj.created_at) if obj.created_at else None

        obj_dict = {
            "id": obj.id,
            "title": obj.title,
            "chart_type": obj.chart_type,
            "chart_data": chart_data,
            "table_name": obj.table_name,
            "user_id": obj.user_id,
            "connection_id": obj.connection_id,
            "prompt": obj.prompt,
            "sql_query": obj.sql_query,
            "created_at": created_at,
        }

        return cls(**obj_dict)


class ChartData(BaseModel):
    prompt: str = Field(..., description="The user's prompt/question")
    chart_type: str = Field(..., description="Type of chart generated")
    chart_data: Union[Dict[str, Any], List[Dict[str, Any]]] = Field(
        ..., description="The chart configuration and data"
    )
    connection_id: int = Field(..., description="ID of the connection used")
    table_name: Optional[str] = Field(None, description="Name of the table queried")
    title: Optional[str] = Field(None, description="Chart title generated by AI")
    sql_query: Optional[str] = Field(None, description="SQL query generated by AI")


class ChartChatRequest(BaseModel):
    prompt: str = Field(
        ..., description="The user's natural language instruction to edit the chart."
    )


class ChartChatResponse(BaseModel):
    response_type: Literal["chart_update", "answer", "clarification", "error"]
    content: str
    updated_chart_data: Optional[ChartResponse] = None


class FilterDefinition(BaseModel):
    field: str
    label: str
    type: Literal["category", "month", "date_range", "numeric_range"]
    values: List[str] = []


class ChartFilterRequest(BaseModel):
    connection_id: int
    sql_query: str
    filter_key: str
    filter_value: str
    filter_type: str = "category"


class ChartFilterResponse(BaseModel):
    data: List[Dict[str, Any]]
    applied_filter: Dict[str, str]
    row_count: int
    drilled_down: bool = False
    original_granularity: Optional[str] = None
    drilled_granularity: Optional[str] = None
    time_range: Optional[Dict[str, str]] = None
    # Populated when a range-valued category filter (e.g. "45-54") was expanded
    # to show individual values within the range instead of a single aggregate.
    range_context: Optional[Dict[str, Any]] = None


class TableInfoResponse(BaseModel):
    id: int
    user_id: int
    connection_id: int
    database_name: str
    table_name: str
    schema_info: dict
    description: str
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, obj):
        if hasattr(obj, "schema_info") and obj.schema_info:
            try:
                if isinstance(obj.schema_info, str):
                    schema_info = json.loads(obj.schema_info)
                else:
                    schema_info = obj.schema_info
            except (json.JSONDecodeError, TypeError):
                schema_info = {}
        else:
            schema_info = {}

        obj_dict = {
            "id": obj.id,
            "user_id": obj.user_id,
            "connection_id": obj.connection_id,
            "database_name": obj.database_name,
            "table_name": obj.table_name,
            "schema_info": schema_info,
            "description": obj.description,
            "created_at": obj.created_at,
            "updated_at": obj.updated_at,
        }

        return cls(**obj_dict)


class UpdateTableDescriptionRequest(BaseModel):
    description: str = Field(..., max_length=1000)


class ColumnInfo(BaseModel):
    """Column information for a table"""
    column_name: str
    column_description: Optional[str] = None
    data_type: Optional[str] = None
    confidence: Optional[float] = None


class JoinInfo(BaseModel):
    """Join/relationship information"""
    join_sql: str
    join_desc: Optional[str] = None
    join_type: Optional[str] = None
    target_table: Optional[str] = None
    confidence: Optional[float] = None


class ColumnInfo(BaseModel):
    datatype: str = ""
    description: str = ""


class JoinEntry(BaseModel):
    join_id: Optional[str] = None
    left_table: Optional[str] = None
    right_table: Optional[str] = None
    left_column: Optional[str] = None
    right_column: Optional[str] = None
    join_sql: Optional[str] = None
    join_type: Optional[str] = None
    edge_type: Optional[str] = None
    join_desc: Optional[str] = None
    source: Optional[str] = None
    target_table: Optional[str] = None


class JoinDirections(BaseModel):
    outgoing: List["JoinEntry"] = Field(default_factory=list)
    incoming: List["JoinEntry"] = Field(default_factory=list)


class ConnectionTableRecommendationResponse(BaseModel):
    table_name: str
    database_name: Optional[str] = None
    schema_name: Optional[str] = None
    table_comment: Optional[str] = None
    table_desc: Optional[str] = None
    columns: Dict[str, ColumnInfo] = Field(default_factory=dict)
    joins: JoinDirections = Field(default_factory=JoinDirections)

    @field_validator("joins", mode="before")
    @classmethod
    def _coerce_joins(cls, v: Any) -> Any:
        if isinstance(v, list):
            return {"outgoing": v, "incoming": []}
        return v

    @field_validator("columns", mode="before")
    @classmethod
    def _coerce_columns(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        coerced: Dict[str, Any] = {}
        for col_name, col_val in v.items():
            if isinstance(col_val, str):
                coerced[col_name] = {"datatype": col_val, "description": ""}
            else:
                coerced[col_name] = col_val
        return coerced
    is_available: bool = True
    is_recommended: bool = False
    is_selected: bool = False
    selection_source: str = "system"
    relevance_score: int = 0
    recommendation_reason: Optional[str] = None
    matched_terms: List[str] = Field(default_factory=list)


class ConnectionTableRecommendationListResponse(BaseModel):
    connection_id: int
    generated_for_user_id: int
    recommendation_status: str
    search: Optional[str] = None
    page: Optional[int] = None
    page_size: Optional[int] = None
    total_table_count: int = 0
    has_more: bool = False
    tables: List[ConnectionTableRecommendationResponse] = Field(default_factory=list)


class ConnectionTableSelectionUpdateRequest(BaseModel):
    selected_tables: List[str] = Field(default_factory=list)


class TableSelectionSaveRequest(BaseModel):
    selected_tables: List[str] = Field(default_factory=list)


class TableSelectionSaveResponse(BaseModel):
    connection_id: int
    selected_tables: List[str]
    total_selected: int


class TablePreferenceUpdateRequest(BaseModel):
    table_desc: Optional[str] = None
    table_comment: Optional[str] = None


class ColumnUpdateRequest(BaseModel):
    datatype: Optional[str] = None
    description: Optional[str] = None


class JoinCreateRequest(BaseModel):
    right_table: str
    left_column: str
    right_column: str
    join_type: Literal["INNER", "LEFT", "RIGHT"] = "INNER"
    edge_type: Literal["FK", "INFERRED", "SEMANTIC"] = "FK"
    join_desc: Optional[str] = None
    force: bool = False


class JoinUpdateRequest(BaseModel):
    right_table: Optional[str] = None
    left_column: Optional[str] = None
    right_column: Optional[str] = None
    join_type: Optional[Literal["INNER", "LEFT", "RIGHT"]] = None
    edge_type: Optional[Literal["FK", "INFERRED", "SEMANTIC"]] = None
    join_desc: Optional[str] = None
    force: bool = False


class JoinListResponse(BaseModel):
    table_name: str
    outgoing: List[JoinEntry] = Field(default_factory=list)
    incoming: List[JoinEntry] = Field(default_factory=list)


class JoinWarningResponse(BaseModel):
    warning: bool = True
    message: str
    requires_confirmation: bool = True


class ConnectionTableMetadataResponse(BaseModel):
    id: Optional[int] = None
    user_id: int
    connection_id: int
    database_name: str
    table_name: str
    schema_name: Optional[str] = None
    table_comment: Optional[str] = None
    schema_info: Dict[str, Any] = Field(default_factory=dict)
    description: Optional[str] = None
    description_status: str = "pending_agent"
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ConnectionTableContextResponse(BaseModel):
    connection_id: int
    generated_for_user_id: int
    recommendation_status: str
    search: Optional[str] = None
    page: Optional[int] = None
    page_size: Optional[int] = None
    total_table_count: int
    has_more: bool = False
    tables: List[ConnectionTableRecommendationResponse] = Field(default_factory=list)
    debug: List[str] = Field(default_factory=list)


class ConnectionSchemaRefreshDispatchResponse(BaseModel):
    request_id: str
    connection_id: int
    status: str
    progress_percent: int = 0
    message: str
    status_url: str


class ConnectionSchemaRefreshStatusResponse(BaseModel):
    request_id: str
    connection_id: int
    status: str
    progress_percent: int
    message: str
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class FileParseStatusResponse(BaseModel):
    connection_id: int
    file_asset_id: Optional[int] = None
    parse_job_id: Optional[int] = None
    refresh_run_id: Optional[int] = None
    source_name: Optional[str] = None
    file_format: Optional[str] = None
    fingerprint: Optional[str] = None
    parser_version: Optional[str] = None
    parse_status: str = "not_started"
    refresh_status: Optional[str] = None
    parse_mode: Optional[str] = None
    trigger_kind: Optional[str] = None
    confidence_score: Optional[float] = None
    requires_review: bool = False
    stale_reason: Optional[str] = None
    schema_changed: Optional[bool] = None
    warnings_count: int = 0
    table_count: int = 0
    sheet_count: int = 0
    last_seen_at: Optional[datetime] = None
    last_parsed_at: Optional[datetime] = None
    last_refresh_at: Optional[datetime] = None
    parse_started_at: Optional[datetime] = None
    parse_finished_at: Optional[datetime] = None
    refresh_started_at: Optional[datetime] = None
    refresh_finished_at: Optional[datetime] = None
    error_code: Optional[str] = None
    error_summary: Optional[str] = None


class FileSheetSnapshotResponse(BaseModel):
    id: int
    sheet_name: str
    sheet_index: int
    used_range: Dict[str, Any] = Field(default_factory=dict)
    row_count: int = 0
    column_count: int = 0
    detected_table_count: int = 0
    confidence_score: Optional[float] = None
    status: str
    summary: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class FileSheetSnapshotListResponse(BaseModel):
    connection_id: int
    parse_job_id: Optional[int] = None
    sheets: List[FileSheetSnapshotResponse] = Field(default_factory=list)


class FileDetectedColumnResponse(BaseModel):
    id: int
    ordinal_position: int
    column_name: str
    source_header_value: Optional[str] = None
    inferred_type: str
    is_nullable: bool = True
    sample_values: List[Any] = Field(default_factory=list)
    confidence_score: Optional[float] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class FileDetectedTableResponse(BaseModel):
    id: int
    sheet_snapshot_id: int
    table_key: str
    table_name: str
    table_index: int
    header_row_index: Optional[int] = None
    start_row: int
    end_row: int
    start_col: int
    end_col: int
    row_count: int = 0
    column_count: int = 0
    confidence_score: Optional[float] = None
    schema_hash: Optional[str] = None
    warning_count: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    columns: List[FileDetectedColumnResponse] = Field(default_factory=list)


class FileDetectedTableListResponse(BaseModel):
    connection_id: int
    parse_job_id: Optional[int] = None
    tables: List[FileDetectedTableResponse] = Field(default_factory=list)


class FileParseWarningResponse(BaseModel):
    id: int
    sheet_snapshot_id: Optional[int] = None
    detected_table_id: Optional[int] = None
    warning_code: str
    severity: str
    message: str
    context: Dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[datetime] = None


class FileParseWarningListResponse(BaseModel):
    connection_id: int
    parse_job_id: Optional[int] = None
    warnings: List[FileParseWarningResponse] = Field(default_factory=list)


class FileQueryRequest(BaseModel):
    query: str = Field(..., min_length=1)


class FileQueryResponse(BaseModel):
    connection_id: int
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    duration_ms: int = 0
    normalized_query: str
    table_names: List[str] = Field(default_factory=list)


class MongoDBQueryRequest(BaseModel):
    mongo_credentials: Dict[str, Any] = Field(
        ..., description="MongoDB connection credentials"
    )
    user_prompt: str = Field(
        ..., description="Natural language prompt to convert to MongoDB query"
    )
    schema_info: Optional[str] = Field(
        None, alias="schema", description="Optional schema information for context"
    )


# =============================================================================
# Dashboards & Widgets
# =============================================================================
class DashboardCreate(BaseModel):
    name: str = Field(..., max_length=255)
    description: Optional[str] = None
    is_default: bool = False
    layout_config: Optional[dict] = None
    include_default_widgets: bool = False


class DashboardUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None
    is_default: Optional[bool] = None
    layout_config: Optional[dict] = None


class DashboardWidgetCreate(BaseModel):
    id: Optional[int] = None
    chart_id: Optional[int] = None
    widget_type: str = Field(..., max_length=100)
    title: str = Field(..., max_length=255)
    position_x: float = 0.0
    position_y: float = 0.0
    width: float = 6.0
    height: float = 4.0
    widget_config: Optional[dict] = None


class DashboardWidgetUpdate(BaseModel):
    chart_id: Optional[int] = None
    widget_type: Optional[str] = Field(None, max_length=100)
    title: Optional[str] = Field(None, max_length=255)
    position_x: Optional[float] = None
    position_y: Optional[float] = None
    width: Optional[float] = None
    height: Optional[float] = None
    widget_config: Optional[dict] = None


class WidgetTitleUpdateRequest(BaseModel):
    title: str = Field(..., max_length=255, description="The new title for the widget.")


class WidgetAxisUpdateRequest(BaseModel):
    x_axis_label: Optional[str] = Field(
        None, description="The display label for the X-axis."
    )
    y_axis_label: Optional[str] = Field(
        None, description="The display label for the Y-axis."
    )
    x_axis: Optional[str] = Field(
        None, description="[DEPRECATED] Use x_axis_label instead."
    )
    y_axis: Optional[str] = Field(
        None, description="[DEPRECATED] Use y_axis_label instead."
    )


class DashboardWidgetResponse(BaseModel):
    id: int
    dashboard_id: int
    chart_id: Optional[int] = None
    widget_type: str
    title: str
    position_x: float
    position_y: float
    width: float
    height: float
    widget_config: Optional[dict] = None
    created_at: datetime
    updated_at: datetime
    chart_data: Optional[dict] = None
    available_filters: List[Dict[str, Any]] = []
    sql_query: Optional[str] = None
    alerts: List["AlertResponse"] = []

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, obj):
        widget_config = None
        if hasattr(obj, "widget_config") and obj.widget_config:
            try:
                widget_config = (
                    json.loads(obj.widget_config)
                    if isinstance(obj.widget_config, str)
                    else obj.widget_config
                )
            except (json.JSONDecodeError, TypeError):
                widget_config = {"error": "Failed to parse widget config."}

        chart_data = None
        if (
            hasattr(obj, "chart")
            and obj.chart
            and hasattr(obj.chart, "chart_data")
            and obj.chart.chart_data
        ):
            try:
                chart_data = (
                    json.loads(obj.chart.chart_data)
                    if isinstance(obj.chart.chart_data, str)
                    else obj.chart.chart_data
                )
            except (json.JSONDecodeError, TypeError):
                chart_data = {"error": "Failed to parse chart data."}

        # Extract convenience fields from widget_config
        available_filters = []
        sql_query = None
        if widget_config:
            available_filters = widget_config.get("available_filters", [])
            sql_query = widget_config.get("sql_query")

        obj_dict = {
            "id": obj.id,
            "dashboard_id": obj.dashboard_id,
            "chart_id": obj.chart_id,
            "widget_type": obj.widget_type,
            "title": obj.title,
            "position_x": obj.position_x,
            "position_y": obj.position_y,
            "width": obj.width,
            "height": obj.height,
            "widget_config": widget_config,
            "created_at": obj.created_at,
            "updated_at": obj.updated_at,
            "chart_data": chart_data,
            "available_filters": available_filters,
            "sql_query": sql_query,
            "alerts": [
                AlertResponse.model_validate(a)
                for a in (getattr(obj, "alerts", None) or [])
            ],
        }

        return cls(**obj_dict)


class DashboardResponse(BaseModel):
    id: int
    user_id: int
    name: str
    description: Optional[str] = None
    dashboard_cover_url: Optional[str] = None
    is_default: bool
    layout_config: Optional[dict] = None
    visible_roles: List[str] = []
    created_at: datetime
    updated_at: datetime
    widgets: List[DashboardWidgetResponse] = []
    is_refreshing: int = 0
    current_user_permission: Optional[str] = None

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, obj):
        if hasattr(obj, "layout_config") and obj.layout_config:
            try:
                if isinstance(obj.layout_config, str):
                    layout_config = json.loads(obj.layout_config)
                else:
                    layout_config = obj.layout_config
            except (json.JSONDecodeError, TypeError):
                layout_config = None
        else:
            layout_config = None

        visible_roles = (
            obj.get_visible_roles() if hasattr(obj, "get_visible_roles") else []
        )

        obj_dict = {
            "id": obj.id,
            "user_id": obj.user_id,
            "name": obj.name,
            "description": obj.description,
            "dashboard_cover_url": getattr(obj, "dashboard_cover_url", None),
            "is_default": bool(obj.is_default) if hasattr(obj, "is_default") else False,
            "layout_config": layout_config,
            "visible_roles": visible_roles,
            "created_at": obj.created_at,
            "updated_at": obj.updated_at,
        }

        return cls(**obj_dict)


class DashboardConfigSaveRequest(BaseModel):
    dashboard_id: Optional[int] = None
    name: str = Field(..., max_length=255)
    description: Optional[str] = None
    is_default: bool = False
    layout_config: Optional[dict] = None


class DashboardSaveRequest(BaseModel):
    dashboard_id: Optional[int] = None
    name: str = Field(..., max_length=255)
    description: Optional[str] = None
    dashboard_cover: Optional[str] = None
    is_default: bool = False
    layout_config: Optional[dict] = None
    widgets: List[DashboardWidgetCreate] = []


class DashboardCoverPreviewRequest(BaseModel):
    dashboard_cover: str = Field(
        ..., description="Image data URL (base64) or direct image URL."
    )


class DashboardCoverPreviewResponse(BaseModel):
    dashboard_cover_url: str


class DashboardCoverUpdateRequest(BaseModel):
    dashboard_cover: str = Field(
        ..., description="Image data URL (base64) or direct image URL."
    )


class DashboardCoverUpdateResponse(BaseModel):
    dashboard_id: int
    dashboard_cover_url: str
    message: str = "Dashboard cover updated successfully"


class DashboardChatRequest(BaseModel):
    prompt: str = Field(
        ..., description="The user's message to the dashboard AI assistant."
    )
    widget_id: Optional[int] = Field(
        None, description="The ID of the widget currently in focus."
    )
    connection_id: Optional[int] = Field(
        None, description="The data source to use, required for new/empty dashboards."
    )
    widget_context: Optional[List[Dict[str, Any]]] = Field(
        None,
        description="Current dashboard widget state (chart types, SQL queries, titles) for context.",
    )
    canvas_layout: Optional[Dict[str, Any]] = Field(
        None,
        description="Grid layout snapshot: {grid_cols: 12, widgets: [{id, title, type, x, y, w, h}]}",
    )
    resume_answer: Optional[Any] = Field(
        None, description="The user's response to a pending clarification interrupt."
    )
    session_id: Optional[Union[str, int]] = Field(
        None, description="The session/thread identifier associated with the active interrupt."
    )


class DashboardChatResponse(BaseModel):
    response_type: Literal[
        "widget_update", "widget_add", "answer", "clarification", "error"
    ]
    content: str
    widget_id: Optional[int] = None
    widget_data: Optional[DashboardWidgetResponse] = None


class DashboardVersionResponse(BaseModel):
    id: int
    dashboard_id: int
    layout_config_snapshot: Optional[dict] = None
    widgets_snapshot: Optional[list] = None
    triggering_prompt: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, obj):
        try:
            layout_config = (
                json.loads(obj.layout_config_snapshot)
                if obj.layout_config_snapshot
                else None
            )
        except (json.JSONDecodeError, TypeError):
            layout_config = None

        try:
            widgets = json.loads(obj.widgets_snapshot) if obj.widgets_snapshot else []
        except (json.JSONDecodeError, TypeError):
            widgets = []

        return cls(
            id=obj.id,
            dashboard_id=obj.dashboard_id,
            layout_config_snapshot=layout_config,
            widgets_snapshot=widgets,
            triggering_prompt=obj.triggering_prompt,
            created_at=obj.created_at,
        )


class DetailedVersionsResponse(BaseModel):
    versions: List[DashboardVersionResponse]
    total_versions: int
    can_undo: bool
    dashboard_id: int


class DashboardListResponse(BaseModel):
    id: int
    user_id: int
    name: str
    description: Optional[str] = None
    dashboard_cover_url: Optional[str] = None
    is_default: bool
    created_at: datetime
    updated_at: datetime
    permission: Optional[str] = None
    is_shared: bool = False
    is_pinned: bool = False

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(
        cls,
        obj,
        permission: Optional[str] = None,
        is_shared: bool = False,
        is_pinned: bool = False,
    ):
        return cls(
            id=obj.id,
            user_id=obj.user_id,
            name=obj.name,
            description=obj.description,
            dashboard_cover_url=getattr(obj, "dashboard_cover_url", None),
            is_default=bool(obj.is_default),
            created_at=obj.created_at,
            updated_at=obj.updated_at,
            permission=permission,
            is_shared=is_shared,
            is_pinned=is_pinned,
        )


class DashboardListPageResponse(BaseModel):
    pinned_dashboards: List[DashboardListResponse] = []
    dashboards: List[DashboardListResponse] = []


class DashboardLogResponse(BaseModel):
    id: int
    dashboard_id: Optional[int] = None
    dashboard_name: str
    user_id: Optional[int] = None
    user_name: str
    action: str
    action_label: str
    triggered_by: str = "user"
    prompt: Optional[str] = None
    before_state: Optional[dict] = None
    after_state: Optional[dict] = None
    created_at: datetime

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, obj):
        def _parse(raw):
            if not raw:
                return None
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return None

        return cls(
            id=obj.id,
            dashboard_id=obj.dashboard_id,
            dashboard_name=obj.dashboard_name,
            user_id=obj.user_id,
            user_name=obj.user_name,
            action=obj.action,
            action_label=obj.action_label,
            triggered_by=getattr(obj, "triggered_by", "user") or "user",
            prompt=getattr(obj, "prompt", None),
            before_state=_parse(obj.before_state),
            after_state=_parse(obj.after_state),
            created_at=obj.created_at,
        )


class DashboardLogsResponse(BaseModel):
    logs: List[DashboardLogResponse]
    total: int
    dashboard_id: int


class PinDashboardResponse(BaseModel):
    dashboard_id: int
    is_pinned: bool


# =============================================================================
# Reports
# =============================================================================
class ReportWidgetCreate(BaseModel):
    chart_id: int
    title: str
    position: Optional[int] = 0
    widget_config: Optional[dict] = None


class ReportCreate(BaseModel):
    name: str = Field(..., max_length=255)
    description: Optional[str] = None
    chart_id: int
    is_default: bool = False


class ReportUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None
    is_default: Optional[bool] = None


class ReportWidgetResponse(BaseModel):
    id: int
    report_id: int
    chart_id: Optional[int] = None
    widget_type: str
    title: str
    position: int
    widget_config: Optional[dict] = None
    chart_data: Optional[dict] = None

    class Config:
        from_attributes = True


class ReportConfigUpdate(BaseModel):
    column_order: List[str] = Field(
        ..., description="An ordered list of column key strings."
    )


class ReportResponse(BaseModel):
    id: int
    user_id: int
    name: str
    description: Optional[str] = None
    is_default: bool
    created_at: datetime
    updated_at: datetime
    widgets: List[ReportWidgetResponse] = []

    class Config:
        from_attributes = True


class ReportChatRequest(BaseModel):
    prompt: str = Field(..., description="The user's message to the AI assistant.")
    is_modification: Optional[bool] = Field(
        None, description="Pre-classified user intent."
    )
    connection_id: Optional[int] = Field(
        None, description="Explicit connection ID for report queries."
    )
    report_context: Optional[Dict[str, Any]] = Field(
        None,
        description="Current report state (query, columns, chart config) for context.",
    )
    resume_answer: Optional[Union[str, dict, list]] = Field(
        None, description="The answer to resume a suspended graph execution."
    )
    session_id: Optional[Union[str, int]] = Field(
        None, description="Active session ID."
    )


class ReportChatResponse(BaseModel):
    response_type: Literal[
        "answer", "modification", "chart_update", "column_reorder", "error"
    ]
    content: str
    updated_chart_data: Optional[dict] = None
    sql_query: Optional[str] = None
    updated_widget_config: Optional[dict] = None


class ReportChatMessageResponse(BaseModel):
    id: int
    report_id: int
    message_type: str
    content: str
    created_at: datetime

    class Config:
        from_attributes = True


class ReportVersionResponse(BaseModel):
    id: int
    report_id: int
    triggering_prompt: Optional[str]
    created_at: datetime

    class Config:
        from_attributes = True


class ReportListResponse(BaseModel):
    id: int
    user_id: int
    name: str
    description: Optional[str] = None
    is_default: bool
    created_at: datetime
    updated_at: datetime
    is_pinned: bool = False

    class Config:
        from_attributes = True

    @classmethod
    def from_orm(cls, obj, is_pinned: bool = False):
        return cls(
            id=obj.id,
            user_id=obj.user_id,
            name=obj.name,
            description=obj.description,
            is_default=bool(obj.is_default),
            created_at=obj.created_at,
            updated_at=obj.updated_at,
            is_pinned=is_pinned,
        )


class ReportListPageResponse(BaseModel):
    pinned_reports: List[ReportListResponse] = []
    reports: List[ReportListResponse] = []


class PinReportResponse(BaseModel):
    report_id: int
    is_pinned: bool


# =============================================================================
# Chat
# =============================================================================
class ChatSessionCreate(BaseModel):
    session_name: str = Field(..., description="Name of the chat session")
    connection_id: Optional[int] = Field(
        None, description="ID of the active connection"
    )
    group_id: Optional[int] = Field(
        None, description="ID of the active connection group (XOR with connection_id)"
    )


class ChatSessionUpdate(BaseModel):
    session_name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="The new name for the chat session.",
    )


class ChatSessionResponse(BaseModel):
    id: int
    session_name: str
    connection_id: Optional[int]
    group_id: Optional[int] = None
    company_code: Optional[str] = None
    database_name: Optional[str] = None
    schema_name: Optional[str] = None
    scope_status: str = "ready"
    session_kind: str = "standard"
    created_at: datetime
    updated_at: datetime
    is_active: int
    is_playground: int = 0
    message_count: int = 0

    class Config:
        from_attributes = True


class ChatSessionSearchMessageMatchResponse(BaseModel):
    message_id: int
    session_id: int
    message_type: str
    created_at: datetime
    excerpt: str
    highlighted_excerpt: str
    message_page: int


class ChatSessionSearchSessionResponse(BaseModel):
    session_id: int
    session_name: str
    highlighted_session_name: Optional[str] = None
    connection_id: Optional[int] = None
    group_id: Optional[int] = None
    updated_at: datetime
    message_count: int = 0
    session_name_match: bool = False
    message_match_count: int = 0
    matched_messages: List[ChatSessionSearchMessageMatchResponse] = Field(
        default_factory=list
    )


class DashboardWidgetSearchResult(BaseModel):
    widget_id: int
    widget_title: str
    highlighted_widget_title: Optional[str] = None


class DashboardSearchResult(BaseModel):
    dashboard_id: int
    dashboard_name: str
    highlighted_dashboard_name: Optional[str] = None
    updated_at: datetime
    name_match: bool = False
    widget_match_count: int = 0
    matched_widgets: List[DashboardWidgetSearchResult] = Field(default_factory=list)


class ReportWidgetSearchResult(BaseModel):
    widget_id: int
    widget_title: str
    highlighted_widget_title: Optional[str] = None


class ReportSearchResult(BaseModel):
    report_id: int
    report_name: str
    highlighted_report_name: Optional[str] = None
    updated_at: datetime
    name_match: bool = False
    widget_match_count: int = 0
    matched_widgets: List[ReportWidgetSearchResult] = Field(default_factory=list)


class ChatSessionSearchResponse(BaseModel):
    query: str
    page_size: int
    session_count: int
    message_match_count: int
    results: List[ChatSessionSearchSessionResponse] = Field(default_factory=list)
    dashboards: List[DashboardSearchResult] = Field(default_factory=list)
    reports: List[ReportSearchResult] = Field(default_factory=list)


class ChatMessageCreate(BaseModel):
    session_id: int = Field(..., description="ID of the chat session")
    message_type: str = Field(..., description="Type of message: 'user' or 'assistant'")
    content: str = Field(..., description="Message content")
    chart_data: Optional[Union[Dict[str, Any], List[Any]]] = Field(
        None,
        description="Chart data if applicable. Supports both object and array payloads.",
    )
    thought_process: Optional[Union[str, Dict[str, Any], List[Any]]] = Field(
        None,
        description="Optional persisted AI thought process for the message. Supports string, object, or array payloads.",
    )
    interrupt_type: Optional[str] = Field(None, description="Interrupt type if message is a planner interrupt")
    planner_payload: Optional[Union[Dict[str, Any], List[Any]]] = Field(
        None, description="Planner payload (plan data, clarification form) for interrupt messages"
    )
    planner_answers: Optional[Union[Dict[str, Any], List[Any]]] = Field(
        None, description="User answers to a planner interrupt"
    )
    steps_log: Optional[List[Any]] = Field(
        None, description="Snapshot of processing phase/step groups for accordion restoration"
    )
    connection_id: Optional[int] = Field(
        None, description="Connection ID if applicable"
    )
    table_name: Optional[str] = Field(None, description="Table name if applicable")
    prompt: Optional[str] = Field(None, description="Original prompt if applicable")
    request_time: Optional[int] = Field(
        None, description="Request time in milliseconds"
    )


class ChartTypeUpdateRequest(BaseModel):
    chart_type: str = Field(..., description="Chart type to set for this chat message")

    @field_validator("chart_type")
    @classmethod
    def validate_chart_type(cls, value: str) -> str:
        allowed_types = {
            "pie",
            "bar",
            "line",
            "column",
            "table",
            "donut",
            "area",
            "scatter",
        }
        normalized = value.strip().lower()
        if normalized not in allowed_types:
            raise ValueError(
                f"chart_type must be one of: {', '.join(sorted(allowed_types))}"
            )
        return normalized


class ChartAxesUpdateRequest(BaseModel):
    x_axis: Optional[str] = Field(None, description="Column name to set as X axis")
    y_axis: Optional[str] = Field(None, description="Column name to set as Y axis")

    @field_validator("x_axis", "y_axis")
    @classmethod
    def normalize_axis_value(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed if trimmed else None


class MessageFeedbackSummary(BaseModel):
    feedback_type: Literal["satisfied", "not_satisfied"]
    comment: Optional[str] = None


class ChatMessageResponse(BaseModel):
    id: int
    session_id: int
    message_type: str
    content: str
    chart_data: Optional[Union[Dict[str, Any], List[Any]]]
    thought_process: Optional[Union[str, Dict[str, Any], List[Any]]]
    interrupt_type: Optional[str]
    planner_payload: Optional[Union[Dict[str, Any], List[Any]]]
    planner_answers: Optional[Union[Dict[str, Any], List[Any]]]
    steps_log: Optional[List[Any]]
    connection_id: Optional[int]
    table_name: Optional[str]
    prompt: Optional[str]
    request_time: Optional[int]
    created_at: datetime
    feedback: Optional[MessageFeedbackSummary] = None

    class Config:
        from_attributes = True

    @staticmethod
    def _decode_jsonish_value(raw_value):
        if raw_value is None:
            return None
        if isinstance(raw_value, str):
            try:
                return json.loads(raw_value)
            except (json.JSONDecodeError, TypeError):
                return raw_value
        return raw_value

    @classmethod
    def from_orm(
        cls,
        obj,
        feedback: Optional[MessageFeedbackSummary] = None,
    ):
        chart_data = cls._decode_jsonish_value(getattr(obj, "chart_data", None))
        thought_process = cls._decode_jsonish_value(getattr(obj, "thought_process", None))
        planner_payload = cls._decode_jsonish_value(getattr(obj, "planner_payload", None))
        planner_answers = cls._decode_jsonish_value(getattr(obj, "planner_answers", None))
        steps_log = cls._decode_jsonish_value(getattr(obj, "steps_log", None))

        obj_dict = {
            "id": obj.id,
            "session_id": obj.session_id,
            "message_type": obj.message_type,
            "content": obj.content,
            "chart_data": chart_data,
            "thought_process": thought_process,
            "interrupt_type": getattr(obj, "interrupt_type", None),
            "planner_payload": planner_payload,
            "planner_answers": planner_answers,
            "steps_log": steps_log,
            "connection_id": obj.connection_id,
            "table_name": obj.table_name,
            "prompt": obj.prompt,
            "request_time": obj.request_time,
            "created_at": obj.created_at,
            "feedback": feedback,
        }

        return cls(**obj_dict)


class ChatMessageContextResponse(BaseModel):
    session_id: int
    focus_message_id: int
    focus_page: int
    page_size: int
    total_messages: int = 0
    total_pages: int = 1
    has_more_before: bool = False
    has_more_after: bool = False
    messages: List[ChatMessageResponse] = Field(default_factory=list)


# =============================================================================
# Agent & Miscellaneous
# =============================================================================
class ConversationMessage(BaseModel):
    role: str = Field(..., description="Message role: 'user' or 'assistant'.")
    content: str = Field(..., description="Message content.")


class SchemaContext(BaseModel):
    table_names: List[str] = Field(
        default_factory=list, description="List of available table names."
    )
    table_descriptions: Dict[str, str] = Field(
        default_factory=dict,
        description="Map of table_name -> user-provided description.",
    )
    semantic_layer_built: bool = Field(
        False,
        description="Whether the semantic layer has been built for this connection.",
    )


class AgentQueryRequest(BaseModel):
    question: str = Field(
        ..., description="The user's natural language question for the database."
    )
    session_id: Optional[int] = Field(
        None,
        description="The ID of the current chat session for conversational context.",
    )
    conversation_history: Optional[List[ConversationMessage]] = Field(
        None,
        description="Recent conversation history from the frontend as fallback context.",
    )
    schema_context: Optional[SchemaContext] = Field(
        None,
        description="Schema metadata from the frontend (table names, descriptions, semantic layer status).",
    )
    context_kb: List[str] = Field(
        default_factory=list,
        description="Optional user-supplied business/context knowledge snippets for playground testing.",
    )
    database_kb: List[str] = Field(
        default_factory=list,
        description="Optional user-supplied database/schema knowledge snippets for playground testing.",
    )
    context_kb_files: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Optional metadata for uploaded context KB files used during playground testing.",
    )
    database_kb_files: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Optional metadata for uploaded database KB files used during playground testing.",
    )
    associated_outputs: Optional[Any] = Field(
        None,
        description="Optional expected output hints or review context for playground testing.",
    )
    selected_tables: Optional[List[str]] = Field(
        None,
        description="Optional explicit table list override. When provided, skips DB preference lookup and uses these tables directly for the nl-sql-agent.",
    )
    is_learning: bool = Field(
        False,
        description="When True and user has admin role, saves the question as a noted rule to knowledge base.",
    )


class PlaygroundQueryRequest(BaseModel):
    """Slim request for admin playground query-test/stream endpoints.
    KB context is auto-fetched from Qdrant; chat history is loaded from DB via session_id.
    """
    message: str = Field(..., min_length=1, description="Natural language question for the database.")
    session_id: Optional[int] = Field(None, description="Chat session ID for history lookup and persistence.")
    selected_tables: Optional[List[str]] = Field(None, description="Table override — skips DB preference lookup when provided.")
    resume_answer: Optional[Union[str, dict]] = Field(None, description="Answer to a previous clarification interrupt — resumes the graph.")


class AgentStep(BaseModel):
    step: int
    message: str
    is_final: bool = False
    payload: Optional[Dict[str, Any]] = None
    # ── Pipeline-phase SSE fields ──────────────────────────────────────────
    # step_type: "pipeline_phase" | "thought_token" | "final_answer"
    step_type: Optional[str] = None
    # phase: "table_scan" | "schema_read" | "sql_generation" | "synthesis"
    phase: Optional[str] = None
    # status: "running" | "done"
    status: Optional[str] = None
    # Human-readable subtitle shown in accordion header
    detail: Optional[str] = None
    # Populated on table_scan done
    tables_found: Optional[List[str]] = None
    # Populated on schema_read done
    columns_found: Optional[int] = None
    # Populated on sql_generation done
    syntax_valid: Optional[bool] = None
    runtime_ms: Optional[int] = None
    # Attached to final_answer for accordion footer badges
    pipeline_summary: Optional[Dict] = None

    # ── Flat payload fields (new direct modes) ─────────────────────────────
    response_type: Optional[str] = None
    content: Optional[str] = None
    options: Optional[List[str]] = None


class KBPipelineEvent(BaseModel):
    step: int
    total_steps: int = 41  # 5 phase events + 17 nodes × 2 (start+complete) + 2 post-pipeline = 41
    event: str  # "phase_start"|"agent_start"|"agent_progress"|"agent_complete"|"phase_complete"|"pipeline_complete"|"error"
    agent: str  # node name e.g. "agent0", "sop_load"
    label: str  # human-readable e.g. "Detecting database capabilities"
    status: str  # "running"|"done"|"error"|"skipped"
    elapsed_seconds: Optional[float] = None
    records_count: Optional[int] = None
    is_final: bool = False
    percent: Optional[int] = None  # 0-100 completion percentage
    batch_done: Optional[int] = None   # for agent_progress: batches completed
    batch_total: Optional[int] = None  # for agent_progress: total batch count
    payload: Optional[Dict[str, Any]] = None  # full result JSON on final event only
    hitl_gate: Optional[str] = None           # "join_clarification" | "approval_gate" — set on hitl_required events
    hitl_run_id: Optional[str] = None         # pipeline run_id that needs human input


class KBCompletionStatus(BaseModel):
    is_ready: bool
    status: str  # idle / running / complete / failed
    percent: int
    completed_at: Optional[str] = None
    total_records: int
    message: str
    next_steps: List[str] = []


class IntentResponse(BaseModel):
    is_modification: bool
    alert_intent: bool = False
    prompt: str


class HistoricalSale(BaseModel):
    Date: str
    Weekly_Sales: float


class ForecastSale(BaseModel):
    Date: str
    Predicted_Sales: float


# =============================================================================
# Alerts
# =============================================================================
class AlertCreate(BaseModel):
    widget_id: int
    operator: str = Field(
        ..., pattern="^(>|<|>=|<=|==)$", description="Comparison operator"
    )
    threshold: float
    cooldown_seconds: int = 300
    alert_name: str = Field(..., alias="name")
    send_email: int = Field(
        0, alias="email_enabled", description="0=off, 1=enabled"
    )  # 0=off, 1=enabled
    recipient_emails: Optional[List[str]] = Field(
        None,
        description="Per-alert recipient emails. Combined with the owner's global notification emails when sending."
    )

    @field_validator("recipient_emails")
    @classmethod
    def validate_recipient_emails(cls, v):
        if v is None:
            return v
        validated = []
        for email in v:
            email = email.strip()
            if email and "@" in email:
                validated.append(email)
        return validated or None


class AlertResponse(BaseModel):
    id: int
    widget_id: int
    operator: str
    threshold: float
    cooldown_seconds: int
    is_active: int
    send_email: int
    alert_name: str = Field(..., serialization_alias="name")
    recipient_emails: Optional[List[str]] = None
    warning: Optional[str] = None

    @field_validator("recipient_emails", mode="before")
    @classmethod
    def parse_recipient_emails(cls, v):
        if v is None or v == "":
            return None
        if isinstance(v, list):
            return v
        try:
            parsed = json.loads(v)
            return parsed if isinstance(parsed, list) else None
        except (json.JSONDecodeError, TypeError):
            return None

    class Config:
        from_attributes = True


# Resolve forward ref: DashboardWidgetResponse.alerts uses "AlertResponse"
DashboardWidgetResponse.model_rebuild()


# =============================================================================
# Scheduling & Sharing
# =============================================================================
class ScheduleRequest(BaseModel):
    interval_minutes: Optional[int] = None


class ShareDashboardPDFRequest(BaseModel):
    dashboard_id: int = Field(..., description="ID of the dashboard to share", gt=0)
    recipient_emails: List[str] = Field(
        ...,
        description="List of recipient email addresses",
        min_length=1,
        max_length=20,
        examples=[["[email protected]", "[email protected]"]],
    )
    include_sender: bool = Field(default=True)
    custom_message: Optional[str] = Field(None, max_length=500)
    custom_subject: Optional[str] = Field(None, max_length=200)

    @field_validator("recipient_emails")
    @classmethod
    def validate_email_format(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("At least one recipient email is required")
        cleaned_emails = list(
            set([email.strip().lower() for email in v if email.strip()])
        )
        if not cleaned_emails:
            raise ValueError("No valid email addresses provided")
        return cleaned_emails


class ShareDashboardPDFResponse(BaseModel):
    success: bool
    message: str
    total_recipients: int
    valid_emails: List[str]
    invalid_emails: Optional[List[str]] = None
    task_id: Optional[str] = None


class ShareReportRequest(BaseModel):
    recipient_emails: List[str] = Field(..., min_length=1, max_length=20)
    include_sender: bool = Field(default=True)
    custom_message: Optional[str] = Field(None, max_length=500)
    custom_subject: Optional[str] = Field(None, max_length=200)

    @field_validator("recipient_emails")
    @classmethod
    def validate_email_format(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("At least one recipient email is required")
        cleaned_emails = list(
            set([email.strip().lower() for email in v if email.strip()])
        )
        if not cleaned_emails:
            raise ValueError("No valid email addresses provided")
        return cleaned_emails


class ShareReportResponse(BaseModel):
    success: bool
    message: str
    total_recipients: int
    valid_emails: List[str]
    invalid_emails: Optional[List[str]] = None
    task_id: Optional[str] = None


class ScheduleFrequency(str, Enum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class ScheduleReportEmailRequest(BaseModel):
    report_id: int = Field(..., gt=0)
    recipient_emails: List[str] = Field(..., min_length=1, max_length=20)
    include_sender: bool = True
    frequency: ScheduleFrequency
    schedule_time: str = Field(..., pattern=r"^([01]?[0-9]|2[0-3]):[0-5][0-9]$")
    timezone: str = "UTC"
    custom_subject: Optional[str] = Field(None, max_length=200)
    custom_message: Optional[str] = Field(None, max_length=500)

    @field_validator("recipient_emails")
    @classmethod
    def validate_emails(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("At least one recipient email is required")
        cleaned = list(set([e.strip().lower() for e in v if e.strip()]))
        if not cleaned:
            raise ValueError("No valid emails provided")
        return cleaned


class ScheduleReportEmailResponse(BaseModel):
    success: bool
    message: str
    schedule_id: int
    next_run_at: Optional[datetime] = None
    valid_emails: List[str]
    invalid_emails: Optional[List[str]] = None


class UpdateReportEmailScheduleRequest(BaseModel):
    recipient_emails: Optional[List[str]] = Field(None, min_length=1, max_length=20)
    include_sender: Optional[bool] = None
    frequency: Optional[ScheduleFrequency] = None
    schedule_time: Optional[str] = Field(
        None, pattern=r"^([01]?[0-9]|2[0-3]):[0-5][0-9]$"
    )
    timezone: Optional[str] = None
    custom_subject: Optional[str] = Field(None, max_length=200)
    custom_message: Optional[str] = Field(None, max_length=500)
    is_active: Optional[bool] = None


class ReportScheduleListItem(BaseModel):
    id: int
    report_id: int
    report_name: str
    frequency: str
    schedule_time: str
    timezone: str
    next_run_at: Optional[datetime]
    is_active: bool
    last_sent_at: Optional[datetime]

    class Config:
        from_attributes = True


# =============================================================================
# Dashboard Scheduled Emails
# =============================================================================

class ScheduleDashboardEmailRequest(BaseModel):
    dashboard_id: int = Field(..., gt=0)
    recipient_emails: List[str] = Field(..., min_length=1, max_length=20)
    include_sender: bool = True
    frequency: ScheduleFrequency
    schedule_time: str = Field(..., pattern=r"^([01]?[0-9]|2[0-3]):[0-5][0-9]$")
    timezone: str = "UTC"
    custom_subject: Optional[str] = Field(None, max_length=200)
    custom_message: Optional[str] = Field(None, max_length=500)

    @field_validator("recipient_emails")
    @classmethod
    def validate_emails(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("At least one recipient email is required")
        cleaned = list(set([e.strip().lower() for e in v if e.strip()]))
        if not cleaned:
            raise ValueError("No valid emails provided")
        return cleaned


class ScheduleDashboardEmailResponse(BaseModel):
    success: bool
    message: str
    schedule_id: int
    next_run_at: Optional[datetime] = None
    valid_emails: List[str]
    invalid_emails: Optional[List[str]] = None


class UpdateDashboardEmailScheduleRequest(BaseModel):
    recipient_emails: Optional[List[str]] = Field(None, min_length=1, max_length=20)
    include_sender: Optional[bool] = None
    frequency: Optional[ScheduleFrequency] = None
    schedule_time: Optional[str] = Field(
        None, pattern=r"^([01]?[0-9]|2[0-3]):[0-5][0-9]$"
    )
    timezone: Optional[str] = None
    custom_subject: Optional[str] = Field(None, max_length=200)
    custom_message: Optional[str] = Field(None, max_length=500)
    is_active: Optional[bool] = None


class DashboardScheduleListItem(BaseModel):
    id: int
    dashboard_id: int
    dashboard_name: str
    frequency: str
    schedule_time: str
    timezone: str
    next_run_at: Optional[datetime]
    is_active: bool
    last_sent_at: Optional[datetime]
    recipient_count: int
    recipient_emails: List[str]

    class Config:
        from_attributes = True


# =============================================================================
# Integrations (Shopify)
# =============================================================================
class ShopifyDetailsRequest(BaseModel):
    code: str
    hmac: str
    host: str
    shop: Optional[str] = None
    state: str
    timestamp: str
    expected_state: str


class ShopifyDetailsResponse(BaseModel):
    success: bool
    shop: Optional[str] = None
    scope: Optional[str] = None
    message: Optional[str] = None
    schema_name: Optional[str] = None


class ShopifyInstallationPublic(BaseModel):
    id: int
    shop: str
    scope: Optional[str] = None
    installed_at: datetime

    class Config:
        from_attributes = True


class ShopifyIngestionPublic(BaseModel):
    installation_id: int
    shop: str
    schema_name: str
    status: str
    last_sync_at: Optional[datetime] = None

    class Config:
        from_attributes = True


# =============================================================================
# Shopify Data & Analytics
# =============================================================================
class ShopifyTableResponse(BaseModel):
    installation_id: int
    shop: str
    schema_name: str
    tables: list[dict]
    total_tables: int


class ShopifyTableDetailResponse(BaseModel):
    shop: str
    schema_name: str
    table_name: str
    columns: list[dict]


class ShopifyTableSampleResponse(BaseModel):
    shop: str
    schema_name: str
    table_name: str
    data: list[dict]
    total_rows: int
    page: int
    limit: int


class InsightGenerationRequest(BaseModel):
    """
    Request model for the generate endpoint.
    force_refresh: Bypasses the Redis cache if True.
    """

    force_refresh: bool = False


class InsightContextResponse(BaseModel):
    """
    Response model for the Context endpoint.
    Simply lists available widgets for insights.
    """

    widget_id: int
    title: str
    last_generated_at: Optional[str] = None


class AirbyteCheckResponse(BaseModel):
    configured: bool
    style: str
    base_url: Optional[str] = None
    has_api_key: bool = False
    has_basic_auth: bool = False


# =============================================================================
# Feedback & Rules
# =============================================================================
class ProposedSQLCandidate(BaseModel):
    """One regenerated SQL candidate with validation metadata."""

    sql: str
    strategy: Optional[str] = None
    rationale: Optional[str] = None
    confidence: Optional[float] = None
    scores: Optional[Dict[str, float]] = None
    exec_ok: Optional[bool] = None
    validator_ok: Optional[bool] = None
    exec_error: Optional[str] = None


class FeedbackCreateRequest(BaseModel):
    """Submit user feedback on an AI response."""

    session_id: Optional[int] = None
    message_id: Optional[int] = None
    feedback_type: Literal["satisfied", "not_satisfied"]
    comment: Optional[str] = Field(None, max_length=2000)
    original_query: Optional[str] = None
    original_sql: Optional[str] = None
    proposed_sql: Optional[List[ProposedSQLCandidate]] = None

    @field_validator("proposed_sql", mode="before")
    @classmethod
    def _normalize_proposed_sql(cls, value):
        return normalize_proposed_sql_entries(value)


class FeedbackResponse(BaseModel):
    """Feedback record returned from API."""

    id: str  # Qdrant point UUID
    feedback_type: str
    user_comment: Optional[str] = None
    original_query: Optional[str] = None
    original_sql: Optional[str] = None
    proposed_sql: Optional[List[ProposedSQLCandidate]] = None
    rule_text: Optional[str] = None
    is_active: bool
    review_status: str = "pending"
    selected_for_context: bool = False
    created_at: str


class FeedbackConflictExisting(BaseModel):
    feedback_id: int
    rule_text: str
    source_question: Optional[str] = None
    score: Optional[float] = None


class FeedbackResolveConflictRequest(BaseModel):
    """User choice after submit returned 409 feedback_conflict. All choices stay pending for admin."""

    choice: Literal["keep_existing", "use_new", "replace_with_text", "cancel"]
    existing_feedback_id: Optional[int] = None
    rule_text: Optional[str] = Field(None, max_length=2000)


class FeedbackUpdateRequest(BaseModel):
    """Admin update to toggle or edit a feedback rule."""

    is_active: Optional[bool] = None
    rule_text: Optional[str] = Field(None, max_length=2000)
    proposed_sql: Optional[List[ProposedSQLCandidate]] = None
    review_notes: Optional[str] = Field(None, max_length=2000)

    @field_validator("proposed_sql", mode="before")
    @classmethod
    def _normalize_proposed_sql(cls, value):
        return normalize_proposed_sql_entries(value)


class AdminKnowledgeGaugeBreakdownItemResponse(BaseModel):
    key: str
    label: str
    weight: float
    numerator: int = 0
    denominator: int = 0
    score: int = 0
    detail: Optional[str] = None


class AdminKnowledgeGaugeResponse(BaseModel):
    key: str
    label: str
    score: int
    level: Literal["low", "medium", "high"]
    numerator: int = 0
    denominator: int = 0
    detail: Optional[str] = None
    breakdown: List[AdminKnowledgeGaugeBreakdownItemResponse] = Field(
        default_factory=list
    )


class AdminKnowledgeTrendPointResponse(BaseModel):
    label: str
    recorded_at: datetime
    knowledge_quality: int
    context_quality: int
    schema_quality: int


class AdminKnowledgeSummaryResponse(BaseModel):
    member_count: int = 0
    feedback_enabled_member_count: int = 0
    total_feedback_count: int = 0
    negative_feedback_count: int = 0
    pending_feedback_count: int = 0
    accepted_feedback_count: int = 0
    declined_feedback_count: int = 0
    active_rule_count: int = 0
    knowledge_file_count: int = 0
    ready_knowledge_file_count: int = 0
    total_connection_count: int = 0
    active_connection_count: int = 0
    selected_table_count: int = 0
    available_table_count: int = 0
    qdrant_available: Optional[bool] = None
    qdrant_feedback_instruction_count: Optional[int] = None
    qdrant_feedback_sql_example_count: Optional[int] = None
    qdrant_company_document_count: Optional[int] = None
    connection_live_count: Optional[int] = None


class AdminKnowledgeOverviewResponse(BaseModel):
    company_code: str
    last_analyzed_at: datetime
    summary: AdminKnowledgeSummaryResponse
    gauges: List[AdminKnowledgeGaugeResponse] = Field(default_factory=list)
    performance_over_time: List[AdminKnowledgeTrendPointResponse] = Field(
        default_factory=list
    )


class AdminKnowledgeUserListItemResponse(BaseModel):
    user_id: int
    name: str
    email: Optional[str] = None
    roles: List[str] = Field(default_factory=list)
    status: str
    can_give_feedback: bool = True
    feedback_count: int = 0
    negative_feedback_count: int = 0
    pending_feedback_count: int = 0
    accepted_feedback_count: int = 0
    declined_feedback_count: int = 0
    last_feedback_at: Optional[datetime] = None


class AdminKnowledgeUserListResponse(BaseModel):
    members: List[AdminKnowledgeUserListItemResponse] = Field(default_factory=list)
    total: int
    page: int
    pages: int


class AdminKnowledgeFeedbackItemResponse(BaseModel):
    feedback_id: int
    qdrant_point_id: str
    company_id: str
    connection_id: int
    connection_name: Optional[str] = None
    user_id: int
    user_name: Optional[str] = None
    user_email: Optional[str] = None
    feedback_type: str
    review_status: str
    selected_for_context: bool
    improvement_type: str
    priority: Literal["low", "medium", "high"]
    user_comment: Optional[str] = None
    original_query: Optional[str] = None
    original_sql: Optional[str] = None
    proposed_sql: Optional[List[ProposedSQLCandidate]] = None
    accepted_sql_index: Optional[int] = None
    regeneration_status: Optional[str] = None
    regeneration_error: Optional[str] = None
    regenerated_at: Optional[datetime] = None
    assistant_response: Optional[str] = None
    rule_text: Optional[str] = None
    relevance_score: Optional[int] = None
    review_notes: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    reviewed_at: Optional[datetime] = None
    reviewed_by_user_id: Optional[int] = None
    reviewed_by_name: Optional[str] = None
    session_id: Optional[int] = None
    message_id: Optional[int] = None


class AdminKnowledgeFeedbackListResponse(BaseModel):
    items: List[AdminKnowledgeFeedbackItemResponse] = Field(default_factory=list)
    total: int
    page: int
    pages: int


class AdminKnowledgeReviewRequest(BaseModel):
    decision: Literal["accept", "decline"]
    rule_text: Optional[str] = Field(None, max_length=2000)
    proposed_sql: Optional[List[ProposedSQLCandidate]] = None
    selected_sql_index: Optional[int] = Field(None, ge=0)
    # Admin-edited SQL for the selected candidate. When non-null on accept, this
    # supersedes the candidate's original generated SQL — the edited string is
    # what gets pushed into knowledge_base_{company} and stamped back onto the
    # proposed_sql[selected_sql_index].sql payload so the drawer reflects the
    # final approved version.
    edited_sql: Optional[str] = Field(None, max_length=20000)
    review_notes: Optional[str] = Field(None, max_length=2000)

    @field_validator("proposed_sql", mode="before")
    @classmethod
    def _normalize_proposed_sql(cls, value):
        return normalize_proposed_sql_entries(value)


class AdminFeedbackConnectionSummaryResponse(BaseModel):
    """Read-only connection-level feedback summary for admin knowledge UI."""

    company_code: str
    connection_id: int
    connection_name: Optional[str] = None
    status: str = Field(description="none | pending | ready | failed")
    feedback_count: int = 0
    feedback_ids: List[int] = Field(default_factory=list)
    summary_text: Optional[str] = None
    updated_at: Optional[datetime] = None
    error: Optional[str] = None


class AdminFeedbackConnectionSummaryRebuildResponse(BaseModel):
    company_code: str
    connection_id: int
    dispatch_status: str
    summary: AdminFeedbackConnectionSummaryResponse


# ── Learning intents review queue ─────────────────────────────────────────────
# Teaching messages (is_learning) captured at runtime, reviewed by admins like
# feedback but tagged as "learning from user intent".

class LearningIntentItemResponse(BaseModel):
    id: int
    company_id: str
    connection_id: int
    connection_name: Optional[str] = None
    user_id: int
    user_name: Optional[str] = None
    user_email: Optional[str] = None
    session_id: Optional[int] = None
    message_id: Optional[int] = None
    original_query: str
    learning_type: str
    extracted_rule: str
    metric_proposal: Optional[Dict[str, Any]] = None
    applied_record_key: Optional[str] = None
    status: str
    instruction_point_id: str
    review_notes: Optional[str] = None
    reviewed_by_user_id: Optional[int] = None
    reviewed_by_name: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class LearningIntentListResponse(BaseModel):
    items: List[LearningIntentItemResponse] = Field(default_factory=list)
    total: int
    page: int
    pages: int


class LearningIntentReviewRequest(BaseModel):
    decision: Literal["accept", "reject"]
    extracted_rule: Optional[str] = Field(None, max_length=2000)
    learning_type: Optional[str] = Field(None, max_length=50)
    metric_proposal: Optional[Dict[str, Any]] = None
    review_notes: Optional[str] = Field(None, max_length=2000)


class AdminPlaygroundConnectionResponse(BaseModel):
    id: int
    type: str
    connectionName: str
    host: str
    port: str
    database: str
    username: str
    user_id: int
    isConnected: int
    schema_name: Optional[str] = None
    role_permissions: List[str] = Field(default_factory=list)
    owner_name: Optional[str] = None
    owner_email: Optional[str] = None
    approved_training_count: int = 0
    can_edit: bool = True
    ingest_job_id: Optional[str] = None
    ingest_status: Optional[str] = None
    ingest_percent: Optional[int] = None
    ingest_step: Optional[str] = None
    chunk_count: Optional[int] = None
    error: Optional[str] = None


class AdminQueryPlaygroundStepResponse(BaseModel):
    step: int
    message: str
    is_final: bool = False
    step_type: Optional[str] = None
    phase: Optional[str] = None
    status: Optional[str] = None
    detail: Optional[str] = None
    payload: Optional[Dict[str, Any]] = None
    pipeline_summary: Optional[Dict[str, Any]] = None
    response_type: Optional[str] = None
    content: Optional[str] = None


class AdminPlaygroundKnowledgeFileResponse(BaseModel):
    file_name: str
    kb_type: str
    content_type: Optional[str] = None
    file_size_bytes: int = 0
    entry_count: int = 0
    entries: List[str] = Field(default_factory=list)
    text_preview: Optional[str] = None


class AdminPlaygroundKnowledgeFileExtractResponse(BaseModel):
    kb_type: str
    entries: List[str] = Field(default_factory=list)
    files: List[AdminPlaygroundKnowledgeFileResponse] = Field(default_factory=list)


class AdminQueryPlaygroundTestResponse(BaseModel):
    connection_id: int
    message: str
    session_id: Optional[int] = None
    steps: List[AdminQueryPlaygroundStepResponse] = Field(default_factory=list)
    final_payload: Optional[Dict[str, Any]] = None
    final_response_type: Optional[str] = None
    sql_query: Optional[str] = None
    context_for_connection: "AdminQueryPlaygroundConnectionContextResponse" = Field(
        default_factory=lambda: AdminQueryPlaygroundConnectionContextResponse()
    )
    result_summary: Dict[str, Any] = Field(default_factory=dict)
    explanation: Dict[str, Any] = Field(default_factory=dict)


class AdminQueryPlaygroundConnectionContextResponse(BaseModel):
    selected_tables: List[str] = Field(default_factory=list)
    approved_training_count: int = 0
    selected_table_count: int = 0
    scope_summary: Optional[str] = None


class AdminPlaygroundSavedKnowledgeEntry(BaseModel):
    text: str
    source_example_id: int
    source_label: Optional[str] = None


class AdminPlaygroundSystemContextEntry(BaseModel):
    """A single context entry from company or user system settings (read-only)."""

    text: str
    source_type: str  # "company_general" | "company_technical" | "user_general" | "user_technical"
    source_label: Optional[str] = None  # human-readable e.g. "Company general prompt"


class AdminPlaygroundDocumentEntry(BaseModel):
    """Metadata for a company document stored in the system."""

    file_name: str
    status: str  # "ready" | "pending" | "failed" | "none"
    is_vectorized: bool
    document_id: int


class AdminPlaygroundSavedKnowledgeResponse(BaseModel):
    connection_id: int
    # KB extracted from approved training examples (test-time entries that were approved)
    context_kb: List[AdminPlaygroundSavedKnowledgeEntry] = Field(default_factory=list)
    database_kb: List[AdminPlaygroundSavedKnowledgeEntry] = Field(default_factory=list)
    total_context_kb_count: int = 0
    total_database_kb_count: int = 0
    # System context from company & user settings (always used in AI prompts)
    company_context: List[AdminPlaygroundSystemContextEntry] = Field(
        default_factory=list
    )
    company_documents: List[AdminPlaygroundDocumentEntry] = Field(default_factory=list)
    user_context: List[AdminPlaygroundSystemContextEntry] = Field(default_factory=list)


class AdminQueryPlaygroundSqlPreviewResponse(BaseModel):
    connection_id: int
    message: str
    session_id: Optional[int] = None
    steps: List[AdminQueryPlaygroundStepResponse] = Field(default_factory=list)
    final_payload: Optional[Dict[str, Any]] = None
    final_response_type: Optional[str] = None
    sql_query: Optional[str] = None


class AdminQueryPlaygroundRunRequest(BaseModel):
    sql_query: str = Field(..., min_length=1)
    ai_steps: List[AdminQueryPlaygroundStepResponse] = Field(default_factory=list)
    question: Optional[str] = None
    mongo_collection: Optional[str] = Field(
        None,
        description=(
            "Target collection for a MongoDB aggregation pipeline. Mongo pipelines "
            "do not carry a collection name, so it is required unless the MetaKB "
            "catalog exposes exactly one collection."
        ),
    )
    context_kb: List[str] = Field(default_factory=list)
    database_kb: List[str] = Field(default_factory=list)
    context_kb_files: List[Dict[str, Any]] = Field(default_factory=list)
    database_kb_files: List[Dict[str, Any]] = Field(default_factory=list)
    associated_outputs: Optional[Any] = None


class AdminQueryPlaygroundRunResponse(BaseModel):
    connection_id: int
    sql_query: str
    ai_steps: List[AdminQueryPlaygroundStepResponse] = Field(default_factory=list)
    columns: List[str] = Field(default_factory=list)
    row_count: int = 0
    data: List[Dict[str, Any]] = Field(default_factory=list)
    context_for_connection: AdminQueryPlaygroundConnectionContextResponse = Field(
        default_factory=AdminQueryPlaygroundConnectionContextResponse
    )
    result_summary: Dict[str, Any] = Field(default_factory=dict)
    explanation: Dict[str, Any] = Field(default_factory=dict)
    # Set when the run pauses for a clarification instead of returning rows.
    status: str = "completed"
    clarification_question: Optional[str] = None
    interrupt_type: Optional[str] = None
    clarification_source: Optional[str] = None
    session_id: Optional[int] = None


class AdminQueryTrainingExampleCreateRequest(BaseModel):
    connection_id: int
    question: Optional[str] = Field(None, min_length=1)  # optional when saving KB chat notes only
    sql_query: Optional[str] = None
    label: Optional[str] = Field(None, max_length=255)
    context_kb: List[str] = Field(default_factory=list)
    database_kb: List[str] = Field(default_factory=list)
    context_kb_files: List[Dict[str, Any]] = Field(default_factory=list)
    database_kb_files: List[Dict[str, Any]] = Field(default_factory=list)
    associated_outputs: Optional[Any] = None
    response_type: Optional[str] = Field(None, max_length=50)
    response_content: Optional[str] = None
    response_payload: Optional[Dict[str, Any]] = None
    approval_notes: Optional[str] = Field(None, max_length=2000)
    pipeline_summary: Optional[Dict[str, Any]] = None
    # KB chat noted rules — saved alongside or instead of the training example
    noted_rules: List[Dict[str, str]] = Field(default_factory=list)  # [{rule_text, noted_at}]
    session_id: Optional[int] = None        # KB chat session for chat-summary generation
    response_summary: Optional[str] = None  # last AI response text for context rule gen


class AdminQueryTrainingExampleUpdateRequest(BaseModel):
    label: Optional[str] = Field(None, max_length=255)
    approval_notes: Optional[str] = Field(None, max_length=2000)
    is_active: Optional[bool] = None
    question: Optional[str] = Field(None, min_length=1)
    sql_query: Optional[str] = Field(None, min_length=1)


class AdminQueryTrainingExampleResponse(BaseModel):
    id: int
    company_id: str
    connection_id: int
    connection_name: Optional[str] = None
    label: Optional[str] = None
    question: str
    sql_query: str
    context_kb: List[str] = Field(default_factory=list)
    database_kb: List[str] = Field(default_factory=list)
    context_kb_files: List[Dict[str, Any]] = Field(default_factory=list)
    database_kb_files: List[Dict[str, Any]] = Field(default_factory=list)
    associated_outputs: Optional[Any] = None
    response_type: Optional[str] = None
    response_content: Optional[str] = None
    response_payload: Optional[Dict[str, Any]] = None
    approval_notes: Optional[str] = None
    is_active: bool = True
    created_by_user_id: Optional[int] = None
    created_by_name: Optional[str] = None
    approved_by_user_id: Optional[int] = None
    approved_by_name: Optional[str] = None
    approved_at: Optional[datetime] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class AdminQueryTrainingExampleListResponse(BaseModel):
    items: List[AdminQueryTrainingExampleResponse] = Field(default_factory=list)
    total: int
    page: int
    pages: int

class AdminPlaygroundTrainingSearchResult(BaseModel):
    """Single training example match from Qdrant vector search"""
    example_id: int
    question: str
    sql_query: str
    label: Optional[str] = None
    company_id: str
    connection_id: int
    score: float = Field(..., description="Similarity score (0.0 to 1.0, higher is better)")
    is_active: bool = True


class AdminPlaygroundTrainingSearchResponse(BaseModel):
    """Response from semantic search of training examples"""
    query: str = Field(..., description="The original search query")
    results: List[AdminPlaygroundTrainingSearchResult] = Field(default_factory=list)
    total_results: int


class FinalSQLResponse(BaseModel):
    """
    The strict output schema for the final SQL response.
    This forces the model to separate code from reasoning.
    """

    sql_query: str = Field(
        ...,
        description="The valid, executable SQL query. Do NOT include markdown formatting (like ```sql).",
    )


class TextResponse(BaseModel):
    """
    Schema for plain text responses (greetings, casual conversation).
    """

    message: str = Field(
        ..., description="A brief, friendly text response to the user."
    )


class ChatInsightRequest(BaseModel):
    chart_data: list
    chart_type: str
    title: str
    sql_query: str


# ---------------------------------------------------------------------------
# Dashboard / Widget refresh-interval schemas
# ---------------------------------------------------------------------------

_MIN_REFRESH_INTERVAL = 15  # minutes — protects system from excessive load


class DashboardRefreshIntervalRequest(BaseModel):
    refresh_interval_minutes: Optional[int] = Field(
        None,
        description=(
            "Refresh every N minutes (minimum 15). "
            "Pass null to disable scheduled refresh for this dashboard."
        ),
    )

    @field_validator("refresh_interval_minutes")
    @classmethod
    def _min_interval(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < _MIN_REFRESH_INTERVAL:
            raise ValueError(f"Minimum refresh interval is {_MIN_REFRESH_INTERVAL} minutes.")
        return v


class WidgetRefreshIntervalRequest(BaseModel):
    refresh_interval_minutes: Optional[int] = Field(
        None,
        description=(
            "Refresh this widget every N minutes (minimum 15). "
            "Pass null to remove the widget override and inherit the dashboard interval."
        ),
    )

    @field_validator("refresh_interval_minutes")
    @classmethod
    def _min_interval(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < _MIN_REFRESH_INTERVAL:
            raise ValueError(f"Minimum refresh interval is {_MIN_REFRESH_INTERVAL} minutes.")
        return v


class WidgetRefreshSettingResponse(BaseModel):
    widget_id: int
    title: str
    chart_id: Optional[int]
    refresh_interval_minutes: Optional[int]       # widget-level (null = inherits dashboard)
    effective_interval_minutes: Optional[int]     # resolved: widget > dashboard > null
    next_refresh_at: Optional[datetime]


class DashboardRefreshSettingsResponse(BaseModel):
    dashboard_id: int
    dashboard_refresh_interval_minutes: Optional[int]
    dashboard_next_refresh_at: Optional[datetime]
    widgets: List[WidgetRefreshSettingResponse]


class ContributionUserItemResponse(BaseModel):
    user_id: int
    name: str
    email: Optional[str] = None
    roles: List[str] = Field(default_factory=list)
    status: str
    can_give_feedback: bool = True
    feedback_count: int = 0
    negative_feedback_count: int = 0
    pending_feedback_count: int = 0
    accepted_feedback_count: int = 0
    declined_feedback_count: int = 0
    last_feedback_at: Optional[datetime] = None


class ContributionFeedbackGroupResponse(BaseModel):
    accepted: List[AdminKnowledgeFeedbackItemResponse] = Field(default_factory=list)
    pending: List[AdminKnowledgeFeedbackItemResponse] = Field(default_factory=list)
    declined: List[AdminKnowledgeFeedbackItemResponse] = Field(default_factory=list)


class ContributionFeedbackSummaryResponse(BaseModel):
    total_accepted: int = 0
    total_pending: int = 0
    total_declined: int = 0
    total_feedback: int = 0


class AdminContributionsResponse(BaseModel):
    members: List[ContributionUserItemResponse] = Field(default_factory=list)
    total_members: int = 0
    feedbacks: ContributionFeedbackGroupResponse = Field(default_factory=ContributionFeedbackGroupResponse)
    feedback_summary: ContributionFeedbackSummaryResponse = Field(default_factory=ContributionFeedbackSummaryResponse)


# =============================================================================
# Connection Groups
# =============================================================================
class ConnectionGroupMemberCreate(BaseModel):
    connection_id: int
    role: str = Field(default="secondary", description="primary|secondary")


class ConnectionGroupCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    members: List[ConnectionGroupMemberCreate] = Field(default_factory=list)


class ConnectionGroupAddMemberRequest(BaseModel):
    connection_id: int
    role: str = Field(default="secondary")


class ConnectionGroupUpdateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class ConnectionGroupJoinEdgeConfirmRequest(BaseModel):
    edge_id: int


class ConnectionGroupManualEdgeRequest(BaseModel):
    from_connection_id: int
    from_table: str
    from_field: str
    to_connection_id: int
    to_table: str
    to_field: str


class ConnectionGroupJoinEdgeResponse(BaseModel):
    id: int
    group_id: int
    from_connection_id: int
    from_table: str
    from_field: str
    to_connection_id: int
    to_table: str
    to_field: str
    direction: str
    confidence: float
    method: str
    status: str
    evidence: Optional[Dict[str, Any]] = None

    class Config:
        from_attributes = True


class ConnectionGroupMemberResponse(BaseModel):
    id: int
    group_id: int
    connection_id: int
    role: str
    member_status: str
    connection_name: Optional[str] = None
    connection_type: Optional[str] = None
    metakb_ready: Optional[bool] = None

    class Config:
        from_attributes = True


class ConnectionGroupResponse(BaseModel):
    id: int
    name: str
    user_id: int
    company_code: Optional[str] = None
    status: str
    pre_score: Optional[float] = None
    relatedness_score: Optional[float] = None
    last_report: Optional[Dict[str, Any]] = None
    members: List[ConnectionGroupMemberResponse] = Field(default_factory=list)
    join_edges: List[ConnectionGroupJoinEdgeResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True
