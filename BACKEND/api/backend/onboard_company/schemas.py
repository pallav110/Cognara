"""Pydantic request/response models for the onboarding API (design §5.1)."""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel


class DiscoverRequest(BaseModel):
    url: str


class DiscoverResponse(BaseModel):
    recommended: List[str]
    other: List[str]


class ProcessRequest(BaseModel):
    url: Optional[str] = None
    selected_urls: Optional[List[str]] = None


class ProcessResponse(BaseModel):
    task_id: str
    status: str


class StatusResponse(BaseModel):
    status: str
    percent: int
    step: Optional[str] = None
    company_profile: Optional[str] = None
    glossary_preview: Optional[List[Dict[str, Any]]] = None
    error: Optional[str] = None


class SourceListItem(BaseModel):
    source: str
    doc_count: int


class SourceListResponse(BaseModel):
    sources: List[SourceListItem]


class DeleteSourceRequest(BaseModel):
    source: str


class UpdateOnboardingStatusRequest(BaseModel):
    has_onboarded: bool

