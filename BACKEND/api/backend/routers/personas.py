from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, status
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import (
    CompanyConfig,
    PersonaVersion,
    User,
    UserPersonaPreference,
    WorkCategory,
    WorkCategoryDocument,
    WorkDepartment,
    WorkTask,
)
from schemas import (
    CategoryFileResponse,
    OrganizationPersonaContextResponse,
    PersonaRuntimeResolutionResponse,
    PersonaVersionCreateRequest,
    PersonaVersionResponse,
    UserPersonaPreferenceResponse,
    UserPersonaPreferenceUpdate,
    WorkCategoryCreate,
    WorkCategoryResponse,
    WorkCategoryUpdate,
    WorkDepartmentCreate,
    WorkDepartmentResponse,
    WorkDepartmentUpdate,
)
from services.persona_service import (
    activate_persona_version,
    create_persona_version,
    dump_json_blob,
    get_user_department_assignment,
    parse_json_blob,
    resolve_persona_runtime,
)
from services.s3_storage import (
    delete_company_document_from_s3,
    extract_s3_key_from_url,
    upload_company_document_to_s3_with_key,
)


router = APIRouter(prefix="/personas", tags=["Personas"])


def _category_request_body_openapi(*, create: bool) -> Dict[str, Any]:
    schema_ref = (
        "#/components/schemas/WorkCategoryCreate"
        if create
        else "#/components/schemas/WorkCategoryUpdate"
    )
    multipart_schema: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "code": {"type": "string"},
            "description": {"type": "string"},
            "general_prompt": {"type": "string"},
            "technical_prompt": {"type": "string"},
            "files": {
                "type": "array",
                "items": {"type": "string", "format": "binary"},
            },
        },
    }
    if not create:
        multipart_schema["properties"]["is_active"] = {"type": "boolean"}
    else:
        multipart_schema["required"] = ["name", "code"]

    return {
        "requestBody": {
            "required": create,
            "content": {
                "application/json": {"schema": {"$ref": schema_ref}},
                "multipart/form-data": {"schema": multipart_schema},
            },
        }
    }


CATEGORY_CREATE_OPENAPI = _category_request_body_openapi(create=True)
CATEGORY_UPDATE_OPENAPI = _category_request_body_openapi(create=False)


def _require_company_code(current_user: User) -> str:
    company_code = getattr(current_user, "company_id", None)
    if not company_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current user is not associated with a company",
        )
    return company_code


def _require_admin(current_user: User) -> None:
    if not current_user.is_admin() and not current_user.is_superadmin():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )


def _absolute_url(request: Request, maybe_relative_url: Optional[str]) -> Optional[str]:
    if not maybe_relative_url:
        return None
    if maybe_relative_url.startswith("http://") or maybe_relative_url.startswith("https://"):
        return maybe_relative_url
    base = str(request.base_url).rstrip("/")
    return f"{base}{maybe_relative_url}"


def _normalize_optional_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip()
    else:
        normalized = str(value).strip()
    return normalized or None


def _normalize_string_input(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _parse_optional_form_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value

    normalized = str(value).strip().lower()
    if not normalized:
        return None
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Invalid boolean value for is_active",
    )


def _raise_validation_error(exc: ValidationError) -> None:
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=jsonable_encoder(exc.errors()),
    )


def _extract_category_uploads(form: Any) -> List[UploadFile]:
    uploads: List[UploadFile] = []
    for key in ("files", "file", "config_files", "config_file"):
        for item in form.getlist(key):
            if getattr(item, "filename", None) is not None and hasattr(item, "read"):
                uploads.append(item)
    return uploads


def _to_category_file_response(
    request: Request,
    doc: WorkCategoryDocument,
) -> CategoryFileResponse:
    return CategoryFileResponse(
        id=doc.id,
        file_name=doc.file_name,
        file_url=_absolute_url(request, doc.file_url) or doc.file_url,
        context_status=doc.context_status,
        context_error=doc.context_error,
        context_updated_at=doc.context_updated_at,
        created_at=doc.created_at,
    )


def _to_category_response(
    request: Request,
    category: WorkCategory,
    *,
    documents: Optional[List[WorkCategoryDocument]] = None,
) -> WorkCategoryResponse:
    return WorkCategoryResponse(
        id=category.id,
        company_code=category.company_code,
        name=category.name,
        code=category.code,
        description=category.description,
        general_prompt=category.general_prompt,
        technical_prompt=category.technical_prompt,
        is_active=bool(category.is_active),
        created_at=category.created_at,
        updated_at=category.updated_at,
        files=[
            _to_category_file_response(request, doc)
            for doc in (documents or [])
        ],
    )


def _to_department_response(
    department: WorkDepartment,
    *,
    category_name: Optional[str] = None,
) -> WorkDepartmentResponse:
    return WorkDepartmentResponse(
        id=department.id,
        company_code=department.company_code,
        category_id=department.category_id,
        category_name=category_name,
        name=department.name,
        code=department.code,
        description=department.description,
        is_active=bool(department.is_active),
        created_at=department.created_at,
        updated_at=department.updated_at,
    )


def _to_persona_version_response(version: PersonaVersion) -> PersonaVersionResponse:
    return PersonaVersionResponse(
        id=version.id,
        company_code=version.company_code,
        scope_type=version.scope_type,
        category_id=version.category_id,
        department_id=version.department_id,
        version_number=version.version_number,
        version_label=version.version_label,
        status=version.status,
        is_active=bool(version.is_active),
        summary=version.summary,
        behavior=parse_json_blob(version.behavior_json),
        tool_policy=parse_json_blob(version.tool_policy_json),
        approval_policy=parse_json_blob(version.approval_policy_json),
        memory_policy=parse_json_blob(version.memory_policy_json),
        change_note=version.change_note,
        created_by_user_id=version.created_by_user_id,
        created_at=version.created_at,
        updated_at=version.updated_at,
        activated_at=version.activated_at,
    )


def _to_user_preference_response(
    preference: UserPersonaPreference,
) -> UserPersonaPreferenceResponse:
    return UserPersonaPreferenceResponse(
        user_id=preference.user_id,
        company_code=preference.company_code,
        preferred_department_id=preference.preferred_department_id,
        preferred_tone=preference.preferred_tone,
        approval_strictness=preference.approval_strictness,
        output_format=preference.output_format,
        communication_style=preference.communication_style,
        general_prompt=preference.general_prompt,
        technical_prompt=preference.technical_prompt,
        preferences=parse_json_blob(preference.preferences_json),
        created_at=preference.created_at,
        updated_at=preference.updated_at,
    )


async def _get_category_or_404(
    db: AsyncSession,
    *,
    company_code: str,
    category_id: int,
) -> WorkCategory:
    stmt = select(WorkCategory).where(
        WorkCategory.id == category_id,
        WorkCategory.company_code == company_code,
    )
    result = await db.execute(stmt)
    category = result.scalar_one_or_none()
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    return category


async def _load_category_documents_by_category_id(
    db: AsyncSession,
    *,
    company_code: str,
    category_ids: List[int],
) -> Dict[int, List[WorkCategoryDocument]]:
    normalized_ids = sorted({category_id for category_id in category_ids if category_id})
    if not normalized_ids:
        return {}

    stmt = (
        select(WorkCategoryDocument)
        .where(
            WorkCategoryDocument.company_code == company_code,
            WorkCategoryDocument.category_id.in_(normalized_ids),
        )
        .order_by(WorkCategoryDocument.created_at.asc(), WorkCategoryDocument.id.asc())
    )
    result = await db.execute(stmt)
    grouped: Dict[int, List[WorkCategoryDocument]] = defaultdict(list)
    for document in result.scalars().all():
        grouped[document.category_id].append(document)
    return grouped


async def _load_category_documents(
    db: AsyncSession,
    *,
    company_code: str,
    category_id: int,
) -> List[WorkCategoryDocument]:
    document_map = await _load_category_documents_by_category_id(
        db,
        company_code=company_code,
        category_ids=[category_id],
    )
    return document_map.get(category_id, [])


async def _parse_category_create_request(
    request: Request,
) -> tuple[WorkCategoryCreate, List[UploadFile]]:
    content_type = (request.headers.get("content-type") or "").lower()
    uploads: List[UploadFile] = []

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        payload = {
            "name": _normalize_string_input(form.get("name")),
            "code": _normalize_string_input(form.get("code")),
            "description": _normalize_optional_text(form.get("description")),
            "general_prompt": _normalize_optional_text(form.get("general_prompt")),
            "technical_prompt": _normalize_optional_text(form.get("technical_prompt")),
        }
        uploads = _extract_category_uploads(form)
    else:
        try:
            payload = await request.json()
        except Exception:
            payload = {}

    try:
        return WorkCategoryCreate(**payload), uploads
    except ValidationError as exc:
        _raise_validation_error(exc)


async def _parse_category_update_request(
    request: Request,
) -> tuple[WorkCategoryUpdate, List[UploadFile]]:
    content_type = (request.headers.get("content-type") or "").lower()
    uploads: List[UploadFile] = []

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        payload: Dict[str, Any] = {}
        if "name" in form:
            payload["name"] = _normalize_string_input(form.get("name"))
        if "code" in form:
            payload["code"] = _normalize_string_input(form.get("code"))
        if "description" in form:
            payload["description"] = _normalize_optional_text(form.get("description"))
        if "general_prompt" in form:
            payload["general_prompt"] = _normalize_optional_text(form.get("general_prompt"))
        if "technical_prompt" in form:
            payload["technical_prompt"] = _normalize_optional_text(form.get("technical_prompt"))
        if "is_active" in form:
            parsed_is_active = _parse_optional_form_bool(form.get("is_active"))
            if parsed_is_active is not None:
                payload["is_active"] = parsed_is_active
        uploads = _extract_category_uploads(form)
    else:
        try:
            payload = await request.json()
        except Exception:
            payload = {}

    try:
        return WorkCategoryUpdate(**payload), uploads
    except ValidationError as exc:
        _raise_validation_error(exc)


async def _attach_category_files(
    db: AsyncSession,
    *,
    category: WorkCategory,
    uploads: List[UploadFile],
) -> None:
    if not uploads:
        return

    for upload in uploads:
        doc_url, doc_key = await upload_company_document_to_s3_with_key(
            category.company_code,
            "category_file",
            upload,
        )
        db.add(
            WorkCategoryDocument(
                company_code=category.company_code,
                category_id=category.id,
                file_name=Path(upload.filename or "document").name,
                file_url=doc_url,
                file_key=doc_key,
                context_status="none",
            )
        )

    # TODO: Route category files into category-scoped context compilation once the
    # foundation layer supports retrieval isolation by category.


async def _delete_category_document_resources(
    db: AsyncSession,
    *,
    category_document: WorkCategoryDocument,
) -> None:
    file_key = (category_document.file_key or "").strip()
    if not file_key and category_document.file_url:
        file_key = extract_s3_key_from_url(category_document.file_url)
    if file_key:
        await delete_company_document_from_s3(file_key)
    await db.delete(category_document)


def _category_delete_blockers_message(
    *,
    department_count: int,
    version_count: int,
    task_count: int,
) -> Optional[str]:
    blockers: List[str] = []
    if department_count:
        blockers.append(f"{department_count} department(s)")
    if version_count:
        blockers.append(f"{version_count} persona version(s)")
    if task_count:
        blockers.append(f"{task_count} task(s)")
    if not blockers:
        return None
    return (
        "Category cannot be deleted because it is still referenced by "
        + ", ".join(blockers)
        + ". Remove or reassign those dependencies first."
    )


async def _get_department_or_404(
    db: AsyncSession,
    *,
    company_code: str,
    department_id: int,
) -> WorkDepartment:
    stmt = select(WorkDepartment).where(
        WorkDepartment.id == department_id,
        WorkDepartment.company_code == company_code,
    )
    result = await db.execute(stmt)
    department = result.scalar_one_or_none()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")
    return department


@router.get("/categories", response_model=List[WorkCategoryResponse])
async def list_categories(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)
    stmt = (
        select(WorkCategory)
        .where(WorkCategory.company_code == company_code)
        .order_by(WorkCategory.name.asc())
    )
    result = await db.execute(stmt)
    categories = result.scalars().all()
    documents_by_category = await _load_category_documents_by_category_id(
        db,
        company_code=company_code,
        category_ids=[category.id for category in categories],
    )
    return [
        _to_category_response(
            request,
            category,
            documents=documents_by_category.get(category.id, []),
        )
        for category in categories
    ]


@router.get("/categories/{category_id}", response_model=WorkCategoryResponse)
async def get_category(
    category_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)
    category = await _get_category_or_404(db, company_code=company_code, category_id=category_id)
    documents = await _load_category_documents(
        db,
        company_code=company_code,
        category_id=category.id,
    )
    return _to_category_response(request, category, documents=documents)


@router.post(
    "/categories",
    response_model=WorkCategoryResponse,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=CATEGORY_CREATE_OPENAPI,
)
async def create_category(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    payload, uploads = await _parse_category_create_request(request)

    stmt = select(WorkCategory).where(
        WorkCategory.company_code == company_code,
        WorkCategory.code == payload.code,
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Category code already exists")

    category = WorkCategory(
        company_code=company_code,
        name=payload.name.strip(),
        code=payload.code,
        description=payload.description,
        general_prompt=payload.general_prompt,
        technical_prompt=payload.technical_prompt,
        is_active=1,
        created_by_user_id=current_user.id,
    )
    db.add(category)
    await db.flush()
    await _attach_category_files(db, category=category, uploads=uploads)
    await db.commit()
    await db.refresh(category)
    documents = await _load_category_documents(
        db,
        company_code=company_code,
        category_id=category.id,
    )
    return _to_category_response(request, category, documents=documents)


@router.patch(
    "/categories/{category_id}",
    response_model=WorkCategoryResponse,
    openapi_extra=CATEGORY_UPDATE_OPENAPI,
)
async def update_category(
    category_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    category = await _get_category_or_404(db, company_code=company_code, category_id=category_id)
    payload, uploads = await _parse_category_update_request(request)
    provided_fields = set(payload.model_fields_set)

    if "code" in provided_fields:
        if payload.code is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="code cannot be null",
            )
    if "code" in provided_fields and payload.code != category.code:
        stmt = select(WorkCategory).where(
            WorkCategory.company_code == company_code,
            WorkCategory.code == payload.code,
            WorkCategory.id != category.id,
        )
        result = await db.execute(stmt)
        if result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Category code already exists")
        category.code = payload.code

    if "name" in provided_fields:
        if payload.name is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="name cannot be null",
            )
        category.name = payload.name.strip()
    if "description" in provided_fields:
        category.description = payload.description
    if "general_prompt" in provided_fields:
        category.general_prompt = payload.general_prompt
    if "technical_prompt" in provided_fields:
        category.technical_prompt = payload.technical_prompt
    if "is_active" in provided_fields:
        category.is_active = 1 if payload.is_active else 0

    await _attach_category_files(db, category=category, uploads=uploads)
    await db.commit()
    await db.refresh(category)
    documents = await _load_category_documents(
        db,
        company_code=company_code,
        category_id=category.id,
    )
    return _to_category_response(request, category, documents=documents)


@router.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(
    category_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    category = await _get_category_or_404(db, company_code=company_code, category_id=category_id)

    department_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(WorkDepartment)
                .where(
                    WorkDepartment.company_code == company_code,
                    WorkDepartment.category_id == category.id,
                )
            )
        ).scalar_one()
        or 0
    )
    version_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(PersonaVersion)
                .where(
                    PersonaVersion.company_code == company_code,
                    PersonaVersion.category_id == category.id,
                )
            )
        ).scalar_one()
        or 0
    )
    task_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(WorkTask)
                .where(
                    WorkTask.company_code == company_code,
                    WorkTask.category_id == category.id,
                )
            )
        ).scalar_one()
        or 0
    )

    blocker_message = _category_delete_blockers_message(
        department_count=department_count,
        version_count=version_count,
        task_count=task_count,
    )
    if blocker_message:
        raise HTTPException(status_code=400, detail=blocker_message)

    documents = await _load_category_documents(
        db,
        company_code=company_code,
        category_id=category.id,
    )
    for document in documents:
        await _delete_category_document_resources(db, category_document=document)

    await db.delete(category)
    await db.commit()
    return None


@router.delete(
    "/categories/{category_id}/files/{file_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_category_file(
    category_id: int,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    await _get_category_or_404(db, company_code=company_code, category_id=category_id)

    result = await db.execute(
        select(WorkCategoryDocument).where(
            WorkCategoryDocument.company_code == company_code,
            WorkCategoryDocument.category_id == category_id,
            WorkCategoryDocument.id == file_id,
        )
    )
    category_document = result.scalar_one_or_none()
    if category_document is None:
        raise HTTPException(status_code=404, detail="Category file not found")

    await _delete_category_document_resources(db, category_document=category_document)
    await db.commit()
    return None


@router.get("/departments", response_model=List[WorkDepartmentResponse])
async def list_departments(
    category_id: Optional[int] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)
    stmt = (
        select(WorkDepartment, WorkCategory.name)
        .join(WorkCategory, WorkDepartment.category_id == WorkCategory.id)
        .where(WorkDepartment.company_code == company_code)
        .order_by(WorkDepartment.name.asc())
    )
    if category_id is not None:
        stmt = stmt.where(WorkDepartment.category_id == category_id)

    result = await db.execute(stmt)
    return [
        _to_department_response(department, category_name=category_name)
        for department, category_name in result.all()
    ]


@router.post("/departments", response_model=WorkDepartmentResponse, status_code=status.HTTP_201_CREATED)
async def create_department(
    request: WorkDepartmentCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    category = await _get_category_or_404(db, company_code=company_code, category_id=request.category_id)

    stmt = select(WorkDepartment).where(
        WorkDepartment.company_code == company_code,
        WorkDepartment.code == request.code,
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Department code already exists")

    department = WorkDepartment(
        company_code=company_code,
        category_id=category.id,
        name=request.name.strip(),
        code=request.code,
        description=request.description,
        is_active=1,
        created_by_user_id=current_user.id,
    )
    db.add(department)
    await db.commit()
    await db.refresh(department)
    return _to_department_response(department, category_name=category.name)


@router.patch("/departments/{department_id}", response_model=WorkDepartmentResponse)
async def update_department(
    department_id: int,
    request: WorkDepartmentUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    department = await _get_department_or_404(
        db,
        company_code=company_code,
        department_id=department_id,
    )

    if request.category_id is not None and request.category_id != department.category_id:
        category = await _get_category_or_404(
            db,
            company_code=company_code,
            category_id=request.category_id,
        )
        department.category_id = category.id

    if request.code and request.code != department.code:
        stmt = select(WorkDepartment).where(
            WorkDepartment.company_code == company_code,
            WorkDepartment.code == request.code,
            WorkDepartment.id != department.id,
        )
        result = await db.execute(stmt)
        if result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Department code already exists")
        department.code = request.code

    if request.name is not None:
        department.name = request.name.strip()
    if request.description is not None:
        department.description = request.description
    if request.is_active is not None:
        department.is_active = 1 if request.is_active else 0

    await db.commit()
    await db.refresh(department)

    category_stmt = select(WorkCategory).where(WorkCategory.id == department.category_id)
    category_result = await db.execute(category_stmt)
    category = category_result.scalar_one_or_none()
    return _to_department_response(department, category_name=category.name if category else None)


@router.get("/categories/{category_id}/versions", response_model=List[PersonaVersionResponse])
async def list_category_persona_versions(
    category_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)
    await _get_category_or_404(db, company_code=company_code, category_id=category_id)

    stmt = (
        select(PersonaVersion)
        .where(
            PersonaVersion.company_code == company_code,
            PersonaVersion.scope_type == "category",
            PersonaVersion.category_id == category_id,
        )
        .order_by(PersonaVersion.version_number.desc())
    )
    result = await db.execute(stmt)
    return [_to_persona_version_response(version) for version in result.scalars().all()]


@router.post(
    "/categories/{category_id}/versions",
    response_model=PersonaVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_category_persona_version(
    category_id: int,
    request: PersonaVersionCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    await _get_category_or_404(db, company_code=company_code, category_id=category_id)

    version = await create_persona_version(
        db,
        company_code=company_code,
        scope_type="category",
        category_id=category_id,
        department_id=None,
        version_label=request.version_label,
        summary=request.summary,
        behavior=request.behavior.model_dump(exclude_none=True, exclude_defaults=True),
        tool_policy=request.tool_policy.model_dump(exclude_none=True, exclude_defaults=True),
        approval_policy=request.approval_policy.model_dump(exclude_none=True, exclude_defaults=True),
        memory_policy=request.memory_policy.model_dump(exclude_none=True, exclude_defaults=True),
        change_note=request.change_note,
        created_by_user_id=current_user.id,
        activate=request.activate,
    )
    return _to_persona_version_response(version)


@router.get("/departments/{department_id}/versions", response_model=List[PersonaVersionResponse])
async def list_department_persona_versions(
    department_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)
    await _get_department_or_404(db, company_code=company_code, department_id=department_id)

    stmt = (
        select(PersonaVersion)
        .where(
            PersonaVersion.company_code == company_code,
            PersonaVersion.scope_type == "department",
            PersonaVersion.department_id == department_id,
        )
        .order_by(PersonaVersion.version_number.desc())
    )
    result = await db.execute(stmt)
    return [_to_persona_version_response(version) for version in result.scalars().all()]


@router.post(
    "/departments/{department_id}/versions",
    response_model=PersonaVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_department_persona_version(
    department_id: int,
    request: PersonaVersionCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)
    department = await _get_department_or_404(
        db,
        company_code=company_code,
        department_id=department_id,
    )

    version = await create_persona_version(
        db,
        company_code=company_code,
        scope_type="department",
        category_id=None,
        department_id=department_id,
        version_label=request.version_label,
        summary=request.summary,
        behavior=request.behavior.model_dump(exclude_none=True, exclude_defaults=True),
        tool_policy=request.tool_policy.model_dump(exclude_none=True, exclude_defaults=True),
        approval_policy=request.approval_policy.model_dump(exclude_none=True, exclude_defaults=True),
        memory_policy=request.memory_policy.model_dump(exclude_none=True, exclude_defaults=True),
        change_note=request.change_note,
        created_by_user_id=current_user.id,
        activate=request.activate,
    )
    return _to_persona_version_response(version)


@router.post("/versions/{version_id}/activate", response_model=PersonaVersionResponse)
async def activate_version(
    version_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    company_code = _require_company_code(current_user)

    stmt = select(PersonaVersion).where(
        PersonaVersion.id == version_id,
        PersonaVersion.company_code == company_code,
    )
    result = await db.execute(stmt)
    version = result.scalar_one_or_none()
    if not version:
        raise HTTPException(status_code=404, detail="Persona version not found")

    version = await activate_persona_version(db, version)
    return _to_persona_version_response(version)


@router.get("/preferences/me", response_model=UserPersonaPreferenceResponse)
async def get_my_persona_preferences(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)
    stmt = select(UserPersonaPreference).where(
        UserPersonaPreference.user_id == current_user.id,
        UserPersonaPreference.company_code == company_code,
    )
    result = await db.execute(stmt)
    preference = result.scalar_one_or_none()

    if not preference:
        return UserPersonaPreferenceResponse(
            user_id=current_user.id,
            company_code=company_code,
        )

    return _to_user_preference_response(preference)


@router.put("/preferences/me", response_model=UserPersonaPreferenceResponse)
async def update_my_persona_preferences(
    request: UserPersonaPreferenceUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)
    assignment = await get_user_department_assignment(
        db,
        user_id=current_user.id,
        company_code=company_code,
    )

    if request.preferred_department_id is not None:
        await _get_department_or_404(
            db,
            company_code=company_code,
            department_id=request.preferred_department_id,
        )
        if assignment and assignment.department_id != request.preferred_department_id:
            raise HTTPException(
                status_code=400,
                detail="Assigned department is controlled by admin. Preferences cannot override it.",
            )

    stmt = select(UserPersonaPreference).where(
        UserPersonaPreference.user_id == current_user.id,
        UserPersonaPreference.company_code == company_code,
    )
    result = await db.execute(stmt)
    preference = result.scalar_one_or_none()

    if not preference:
        preference = UserPersonaPreference(
            user_id=current_user.id,
            company_code=company_code,
        )
        db.add(preference)

    preference.preferred_department_id = request.preferred_department_id
    preference.preferred_tone = request.preferred_tone
    preference.approval_strictness = request.approval_strictness
    preference.output_format = request.output_format
    preference.communication_style = request.communication_style
    preference.general_prompt = request.general_prompt
    preference.technical_prompt = request.technical_prompt
    preference.preferences_json = dump_json_blob(request.preferences)

    await db.commit()
    await db.refresh(preference)
    return _to_user_preference_response(preference)


@router.get("/runtime/me", response_model=PersonaRuntimeResolutionResponse)
async def resolve_my_runtime_persona(
    category_id: Optional[int] = Query(default=None),
    department_id: Optional[int] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = _require_company_code(current_user)

    try:
        resolution = await resolve_persona_runtime(
            db,
            company_code=company_code,
            user_id=current_user.id,
            category_id=category_id,
            department_id=department_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    company = resolution["company"]
    config = resolution["company_config"]
    category = resolution["category"]
    department = resolution["department"]
    active_category_persona = resolution["active_category_persona"]
    active_department_persona = resolution["active_department_persona"]
    preference = resolution["user_preference"]

    category_name = category.name if category else None
    if department and not category_name:
        category_stmt = select(WorkCategory).where(WorkCategory.id == department.category_id)
        category_result = await db.execute(category_stmt)
        linked_category = category_result.scalar_one_or_none()
        category_name = linked_category.name if linked_category else None

    return PersonaRuntimeResolutionResponse(
        organization=OrganizationPersonaContextResponse(
            company_code=company_code,
            company_name=company.name if company else None,
            title=config.title if config else None,
            prompt=(config.general_prompt or config.prompt) if config else None,
            general_prompt=config.general_prompt if config else None,
            technical_prompt=config.technical_prompt if config else None,
        ),
        category=_to_category_response(category) if category else None,
        department=(
            _to_department_response(department, category_name=category_name)
            if department else None
        ),
        active_category_persona=(
            _to_persona_version_response(active_category_persona)
            if active_category_persona else None
        ),
        active_department_persona=(
            _to_persona_version_response(active_department_persona)
            if active_department_persona else None
        ),
        user_preference=(
            _to_user_preference_response(preference)
            if preference else None
        ),
        resolved_behavior=resolution["resolved_behavior"],
        resolved_tool_policy=resolution["resolved_tool_policy"],
        resolved_approval_policy=resolution["resolved_approval_policy"],
        resolved_memory_policy=resolution["resolved_memory_policy"],
        resolution_order=resolution["resolution_order"],
    )
