"""Shared request shapes for authenticated HTTP and model tools."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

GuideModule = Literal["query", "retrieval", "entry", "worker", "maintenance", "article", "writing"]
ReadView = Literal["full", "compact"]
QueryKind = Literal["original", "source", "concept", "topic", "submission", "asset"]
ReviewOrdinals = Annotated[list[Annotated[int, Field(ge=0, strict=True)]], Field(min_length=1, max_length=3)]


class MaintenanceBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selection_id: str
    ordinals: ReviewOrdinals


class Source(BaseModel):
    doc: str
    revision: str
    location: str


class ReadRequest(BaseModel):
    doc: str
    start: int = Field(default=0, ge=0)
    length: int = Field(default=16000, ge=1, le=24000)
    expected_revision: str | None = None
    expected_text_revision: str | None = None
    location: str | None = None


class ReviewObservation(BaseModel):
    """A comparison snapshot, never a document selection or write grant."""

    model_config = ConfigDict(extra="forbid")
    doc: str = Field(pattern=r"^[0-9a-f]{32}$")
    path: str
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    baseline_receipt_id: str | None
    dependency_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    review_key: str


class MaintenanceSelectionRequest(BaseModel):
    """Observes candidates without selecting any files for a write grant."""

    model_config = ConfigDict(extra="forbid")
    directory: str = "Library"
    limit: int | None = Field(default=None, ge=1, le=200, strict=True)


class CreationRequest(BaseModel):
    """A bounded work proposal; only trusted admission can issue its grant."""

    model_config = ConfigDict(extra="forbid")
    purpose: Literal["requested_knowledge_page"]
    paths: list[str] | None = Field(default=None, max_length=16)


class GrantReadmissionRequest(BaseModel):
    """An owner explicitly narrows retained work; the original job is reused."""

    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(default_factory=list, max_length=5000)
    creation: CreationRequest | None = None
    expected_attempt: int | None = Field(default=None, ge=0, strict=True)
    expected_vault_id: str | None = None
    operation_id: str | None = Field(default=None, min_length=1, max_length=200)


class JobControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_attempt: int | None = Field(default=None, ge=0, strict=True)
    expected_vault_id: str | None = None
    operation_id: str | None = Field(default=None, min_length=1, max_length=200)


class JobProgress(BaseModel):
    total: int = Field(ge=0)
    completed: int = Field(ge=0)
    attention: int = Field(ge=0)
    failed: int = Field(ge=0)


class JobOutcome(BaseModel):
    doc_id: str | None
    path: str
    revision: str


class JobEffects(BaseModel):
    recorded: int = Field(default=0, ge=0)
    applied: int = Field(default=0, ge=0)
    index_pending: int = Field(default=0, ge=0)


class JobSnapshot(BaseModel):
    """A bounded notification; the job detail retains the complete evidence."""
    model_config = ConfigDict(extra="forbid")
    job_id: str
    state_version: int = Field(ge=1)
    attempt: int = Field(ge=0)
    status: str
    settlement_phase: Literal["none", "pending", "confirmed", "attention", "unconfirmed"]
    worker_session_id: str | None
    scope: str = Field(max_length=512)
    scope_truncated: bool
    progress: JobProgress
    outcome_refs: list[JobOutcome] = Field(max_length=10)
    outcome_count: int = Field(ge=0)
    outcome_refs_truncated: bool
    effects: JobEffects = Field(default_factory=JobEffects)
    recording_pending: int = Field(default=0, ge=0)
    error: str | None = Field(max_length=512)
    error_truncated: bool
    created_at: str
    updated_at: str


class JobCard(JobSnapshot):
    vault_id: str
    subscriber_id: str
    origin_request_id: str
    received_at: str
    # This read's authority/availability is independent of the job version.
    current_state: Literal["available", "unavailable"] = "unavailable"
    current_index_pending: int | None = Field(default=None, ge=0)


class JobItemDetail(BaseModel):
    key: str
    doc: str | None
    path: str
    status: str
    error: str | None
    execution: dict[str, Any] | None


class JobOutputDetail(BaseModel):
    receipt_id: str
    doc: str | None
    path: str
    revision: str | None
    current_path: str | None
    current_revision: str | None
    operation: str
    status: str
    readback_status: Literal["unknown", "unverified", "not_required"]
    reason: str
    change_id: str | None
    attempt: int | None
    details: dict[str, Any]


class JobActions(BaseModel):
    verify: bool
    retry: bool
    readmit: bool
    blocked_reason: str | None


class JobDetail(BaseModel):
    job_id: str
    vault_id: str
    state_version: int
    current_attempt: int
    attempt: int
    attempts: list[int]
    status: str
    settlement_phase: str
    error: str | None
    items: list[JobItemDetail]
    outputs: list[JobOutputDetail]
    next_offset: int | None
    actions: JobActions


class JobOutputPage(BaseModel):
    receipt_id: str
    doc: str | None
    path: str
    revision: str
    view: Literal["history", "current"]
    content: str
    start: int
    next_start: int | None
    characters: int


class ReadBatch(BaseModel):
    items: list[ReadRequest] = Field(min_length=1, max_length=20)
    budget_chars: int = Field(default=24000, ge=1, le=96000)
    view: ReadView = "full"
    reuse_delivered: bool = False


class RawEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    locator: str
    expected_block_hash: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    expected_text: str
    replacement: str
    kind: Literal["correction", "addition", "annotation"]


class RevisionBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    doc: str
    expected_revision: str
    reason: str = Field(min_length=1)
    item_doc: str | None = None


class PatchRevision(RevisionBase):
    operation: Literal["patch"]
    edits: list[RawEdit] = Field(min_length=1, max_length=100)
    frontmatter_patch: dict[str, Any] | None = None
    tags: list[str] | None = None
    aliases: list[str] | None = None
    sources: list[Source] | None = None


class SourceCheck(Source):
    resource: str
    occurrence: str | None = None
    original_location: str | None = None
    text_revision: str | None = None


class ConfirmRevision(RevisionBase):
    operation: Literal["confirm_sources"]
    checks: list[SourceCheck] = Field(min_length=1, max_length=100)


class NoChangeRevision(RevisionBase):
    operation: Literal["no_change"]


Revision = Annotated[PatchRevision | ConfirmRevision | NoChangeRevision, Field(discriminator="operation")]
