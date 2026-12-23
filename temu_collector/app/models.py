"""Pydantic v2 data models and constants for Temu image collector runs."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field

from app.config import TemuPreset, TemuTemplate

NO_MATCH_MESSAGE: str = "没有采集到相应同款产品"


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


class RunStatus(str, Enum):
    """Lifecycle states of a collection and image-generation run."""

    CREATED = "created"
    COLLECTING = "collecting"
    AWAITING_HUMAN_VERIFICATION = "awaiting_human_verification"
    COLLECTED = "collected"
    PROCESSING_AI = "processing_ai"
    COMPLETED = "completed"
    NO_MATCH = "no_match"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CandidateItem(BaseModel):
    """Deduplicated candidate image collected from Taobao."""

    candidate_id: str
    filename: str
    shop_id: str
    shop_name: str
    item_url: str
    source_kind: str
    width: int
    height: int
    merged_shops: list[str] = Field(default_factory=list)
    selected: bool = False
    has_mismatched_seller_logo: bool = False
    logo_note: str | None = None
    angle: str | None = None
    presentation: str | None = None
    subject_variant: str | None = None


class CleanedItem(BaseModel):
    """Cleaned reference image output derived from a verified candidate."""

    item_id: str
    candidate_id: str
    source_filename: str
    output_filename: str | None = None
    shop_name: str
    status: str
    angle: str | None = None
    presentation: str | None = None
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    aspect_warning: bool = False
    error: str | None = None


class TemuItem(BaseModel):
    """Generated Temu-style product image output."""

    item_id: str
    template_id: str
    template_name: str
    output_filename: str | None = None
    status: str
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    error: str | None = None


class RunManifest(BaseModel):
    """Persistent manifest describing a single collector run."""

    run_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    status: RunStatus
    sub_stage: str | None = None
    source_filename: str
    product_hint: str = ""
    temu_preset: TemuPreset = TemuPreset.SQUARE_1_1
    generate_temu_on_no_match: bool = True
    max_cleaned_images: int = 15
    nano_banana_concurrency: int = 5
    is_manual_links: bool = False
    manual_urls: list[str] = Field(default_factory=list)
    templates: list[TemuTemplate] = Field(default_factory=list)
    match_found: bool | None = None
    match_message: str | None = None
    verification_reason: str | None = None
    error_message: str | None = None
    candidates: list[CandidateItem] = Field(default_factory=list)
    cleaned_items: list[CleanedItem] = Field(default_factory=list)
    temu_items: list[TemuItem] = Field(default_factory=list)
