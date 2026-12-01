"""Shared constants and enums for the onboard_company feature package."""
from enum import Enum

ALLOWLIST_PATHS = [
    "/",
    "/about",
    "/about-us",
    "/company",
    "/products",
    "/solutions",
    "/services",
    "/what-we-do",
    "/platform",
    "/industries",
    "/pricing",
]

WEBSITE_PAGE_CAP = 8
CHUNK_TOKENS = 2000


class DocType(str, Enum):
    COMPANY_PROFILE = "company_profile"
    COMPANY_FACT = "company_fact"
    GLOSSARY_TERM = "glossary_term"


class JobStatus(str, Enum):
    PROCESSING = "processing"
    COMPLETE = "complete"
    FAILED = "failed"
