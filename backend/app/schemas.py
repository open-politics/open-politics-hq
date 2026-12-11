"""API Schemas for OSINT Kernel (schemas.py)
================================================
Re-export hub: imports from domain schemas where available.
Identity and conversational_intelligence schemas live in their domains.
Remaining schemas (content, annotation, flow, search, sharing, auth) will be
extracted to domain schemas in a follow-up. See `backend/app/api/OVERVIEW.md`.
Existing code uses: from app.schemas import *
"""

from __future__ import annotations

from app.core.config import settings
from app.api.modules.identity_infospace_user.schemas import (
    UserOut,
    UserPublicProfile,
    UsersOut,
    UserCreate,
    UserCreateOpen,
    UserUpdate,
    UserUpdateMe,
    UserProfileUpdate,
    UserProfileStats,
    UserUIPreferences,
    HandleUpdate,
    HandleCheck,
    UserSearchResult,
    InvitationCreate,
    InvitationOut,
    CollaboratorOut,
    InfospaceBase,
    InfospaceCreate,
    InfospaceRead,
    InfospaceUpdate,
    InfospacesOut,
    UpdatePassword,
    Token,
    TokenPayload,
    NewPassword,
    Message,
)

from datetime import datetime, timezone
import enum
import logging
from enum import Enum
from typing import Any, Dict, List, Optional, Literal, Union, Set
from dataclasses import dataclass

from sqlmodel import SQLModel, Field
from pydantic import BaseModel, computed_field, ConfigDict, field_validator, model_validator

from app.api.modules.annotation.schema_map import (
    SchemaMap,
    SchemaRefCycleError,
    schema_map_for,
)

logger = logging.getLogger(__name__)

from .models import (
    AssetKind,
    UserBase,
    UserTier,
    PermissionLevel,
    ResultStatus,
    RunStatus,
    TaskStatus,
    TaskType,
    ResourceType,
    AnnotationSchemaTargetLevel,
    Modality,
    ProcessingStatus,
)

# ─────────────────────────────────────────────── SSE ──── #

class SSEError(BaseModel):
    """Error payload for SSE streaming endpoints."""
    detail: str

# ────────────────────────────────────────────── User & Auth ──── #

# New Models for Justification Configuration (moved up to fix forward references)
class EvidenceRigor(str, enum.Enum):
    """Evidence rigor levels for formal research annotation."""
    MINIMAL = "minimal"      # 1-2 text snippets
    STANDARD = "standard"    # 3-5 text snippets
    THOROUGH = "thorough"    # 5-8 text snippets
    EXHAUSTIVE = "exhaustive" # 8+ text snippets

class FieldJustificationConfig(SQLModel):
    enabled: bool
    custom_prompt: Optional[str] = None
    rigor_level: Optional[EvidenceRigor] = None  # Evidence rigor level for this field


@dataclass
class SearchResult:
    """Standardized search result with enhanced metadata."""
    title: str
    url: str
    content: str
    score: Optional[float] = None
    provider: str = "unknown"
    raw_data: Optional[Dict[str, Any]] = None
    
    def __post_init__(self):
        # No content_hash here. A search result is not an asset; the hash it used to
        # stamp (title|url|content[:500]) was a fourth formula that nothing read —
        # web_search's fetch hands the text to AssetBuilder, which derives the one hash.
        self.domain = self._extract_domain()

    def _extract_domain(self) -> str:
        from urllib.parse import urlparse
        try:
            return urlparse(self.url).netloc
        except Exception:
            return "unknown"

class SearchFilter:
    """Configuration for filtering search results."""
    
    def __init__(self):
        self.allowed_domains: Optional[Set[str]] = None
        self.blocked_domains: Optional[Set[str]] = None
        self.required_keywords: Optional[List[str]] = None
        self.blocked_keywords: Optional[List[str]] = None
        self.min_content_length: Optional[int] = None
        self.max_content_length: Optional[int] = None
        self.min_score: Optional[float] = None
        self.url_patterns: Optional[List[str]] = None  # Regex patterns for URLs
        self.content_patterns: Optional[List[str]] = None  # Regex patterns for content
        
    def matches(self, result: SearchResult) -> bool:
        """Check if a search result matches the filter criteria."""
        # Domain filtering
        if self.allowed_domains and result.domain not in self.allowed_domains:
            return False
        if self.blocked_domains and result.domain in self.blocked_domains:
            return False
            
        # Keyword filtering
        if self.required_keywords:
            content_lower = f"{result.title} {result.content}".lower()
            if not any(keyword.lower() in content_lower for keyword in self.required_keywords):
                return False
                
        if self.blocked_keywords:
            content_lower = f"{result.title} {result.content}".lower()
            if any(keyword.lower() in content_lower for keyword in self.blocked_keywords):
                return False
                
        # Content length filtering
        if self.min_content_length and len(result.content) < self.min_content_length:
            return False
        if self.max_content_length and len(result.content) > self.max_content_length:
            return False
            
        # Score filtering
        if self.min_score and (result.score is None or result.score < self.min_score):
            return False
            
        # URL pattern filtering
        if self.url_patterns:
            import re
            if not any(re.search(pattern, result.url) for pattern in self.url_patterns):
                return False
                
        # Content pattern filtering
        if self.content_patterns:
            import re
            content_text = f"{result.title} {result.content}"
            if not any(re.search(pattern, content_text, re.IGNORECASE) for pattern in self.content_patterns):
                return False
                
        return True

# ─────────────────────────────────────────────── Task & Flow ──── #
from app.api.modules.flow.schemas import (
    TaskBase, TaskCreate, TaskUpdate, TaskRead, TasksOut,
    FlowStepConfig, FlowBase, FlowCreate, FlowUpdate, FlowRead, FlowsOut,
    FlowExecutionCreate, FlowExecutionRead, FlowExecutionsOut,
)

# ─────────────────────────────────────────────── Source ──── #

class SourceBase(SQLModel):
    name: str
    kind: str
    details: Dict[str, Any] = {}
    on_drift: Optional[str] = None

    @field_validator("on_drift", mode="before")
    @classmethod
    def _validate_on_drift(cls, v):
        if v is not None and v not in ("skip", "supersede", "update"):
            raise ValueError("on_drift must be skip, supersede, update, or null")
        return v

class SourceCreate(SourceBase):
    # ═══ STREAMING CONFIGURATION ═══
    is_active: Optional[bool] = False
    poll_interval_seconds: Optional[int] = 300
    output_bundle_id: Optional[int] = None
    max_poll_failures: Optional[int] = None

class SourceUpdate(SQLModel):
    name: Optional[str] = None
    kind: Optional[str] = None
    details: Optional[Dict[str, Any]] = None
    on_drift: Optional[str] = None
    max_poll_failures: Optional[int] = None
    # ═══ STREAMING UPDATES ═══
    is_active: Optional[bool] = None
    poll_interval_seconds: Optional[int] = None
    output_bundle_id: Optional[int] = None

    @field_validator("on_drift", mode="before")
    @classmethod
    def _validate_on_drift(cls, v):
        if v is not None and v not in ("skip", "supersede", "update"):
            raise ValueError("on_drift must be skip, supersede, update, or null")
        return v

class SourceRead(SourceBase):
    id: int
    uuid: str
    infospace_id: int
    user_id: int
    status: str
    created_at: datetime
    updated_at: datetime
    error_message: Optional[str]
    source_metadata: Optional[Dict[str, Any]] = {}
    monitoring_tasks: List[TaskRead] = []
    asset_count: Optional[int] = None
    
    group: Optional[str] = None

    # ═══ STREAMING FIELDS ═══
    is_active: bool
    poll_interval_seconds: int
    output_bundle_id: Optional[int] = None
    cursor_state: Optional[Dict[str, Any]] = {}
    last_poll_at: Optional[datetime] = None
    next_poll_at: Optional[datetime] = None
    items_last_poll: int = 0
    total_items_ingested: int = 0
    consecutive_failures: int = 0
    last_error_at: Optional[datetime] = None
    on_drift: Optional[str] = None
    max_poll_failures: Optional[int] = None

    @computed_field  # type: ignore[misc]
    @property
    def is_monitored(self) -> bool:
        """True if the source has any enabled monitoring tasks."""
        if not self.monitoring_tasks:
            return False
        return any(task.is_enabled for task in self.monitoring_tasks)
    
    @computed_field  # type: ignore[misc]
    @property
    def stream_health(self) -> str:
        """Return health indicator: healthy, degraded, failing."""
        threshold = self.max_poll_failures or 5
        if self.consecutive_failures >= threshold:
            return "failing"
        elif self.consecutive_failures >= max(1, threshold // 2):
            return "degraded"
        return "healthy"


class SourceGroupAssign(SQLModel):
    """Put sources into a group (or ``None`` to ungroup). One verb covers move,
    multi-move, rename (ids = the group's members) and dissolve."""
    source_ids: List[int]
    group: Optional[str] = None

    @field_validator("group", mode="before")
    @classmethod
    def _normalize_group(cls, v):
        if v is None:
            return None
        v = str(v).strip()
        return v or None

class SourcesOut(SQLModel):
    data: List[SourceRead]
    count: int

class SourceTransferRequest(SQLModel):
    source_ids: List[int]
    target_infospace_id: int
    target_user_id: int

class SourceTransferResponse(SQLModel):
    message: str
    source_id: int
    infospace_id: int

# Monitoring source configurations are documented in 
# backend/app/api/docs/MONITORING_ARCHITECTURE.md

# ─────────────────────────────────────────────── Asset ──── #

class AssetBase(SQLModel):
    title: Optional[str] = None
    kind: AssetKind
    stub: bool = False

class AssetCreate(AssetBase):
    user_id: Optional[int] = None
    infospace_id: Optional[int] = None
    parent_asset_id: Optional[int] = None
    part_index: Optional[int] = None
    text_content: Optional[str] = None
    blob_path: Optional[str] = None
    cells: Optional[Dict[str, Any]] = None
    source_identifier: Optional[str] = None
    facets: Optional[Dict[str, Any]] = None
    file_info: Optional[Dict[str, Any]] = None
    modalities: Optional[List[str]] = None
    event_timestamp: Optional[datetime] = None
    processing_status: Optional[ProcessingStatus] = None
    content_hash: Optional[str] = None  # For deduplication
    tags: Optional[List[str]] = None

class AssetUpdate(SQLModel):
    title: Optional[str] = None
    kind: Optional[AssetKind] = None
    stub: Optional[bool] = None
    text_content: Optional[str] = None
    blob_path: Optional[str] = None
    source_identifier: Optional[str] = None
    facets: Optional[Dict[str, Any]] = None
    file_info: Optional[Dict[str, Any]] = None
    event_timestamp: Optional[datetime] = None
    tags: Optional[List[str]] = None

class AssetRead(AssetBase):
    id: int
    uuid: str
    title: str
    stub: bool = False
    parent_asset_id: Optional[int]
    part_index: Optional[int]
    infospace_id: int
    source_id: Optional[int]
    created_at: datetime
    text_content: Optional[str] = None
    blob_path: Optional[str] = None
    source_identifier: Optional[str] = None
    facets: Optional[Dict[str, Any]] = None
    file_info: Optional[Dict[str, Any]] = None
    content_hash: Optional[str] = None
    fragments: Optional[Dict[str, Any]] = None
    user_id: Optional[int] = None
    updated_at: datetime
    event_timestamp: Optional[datetime] = None
    processing_status: ProcessingStatus = ProcessingStatus.READY
    processing_error: Optional[str] = None
    tags: List[str] = []
    enrichment_resolved: Optional[List[str]] = None

    @field_validator("tags", mode="before")
    @classmethod
    def _coerce_tags(cls, v):
        return v if v is not None else []
    modalities: Optional[List[str]] = None

    # Helper flags
    @computed_field  # type: ignore[misc]
    @property
    def is_container(self) -> bool:
        """True if this asset can have child assets."""
        from app.api.modules.content.types import get_content_type_registry
        desc = get_content_type_registry().by_kind(self.kind)
        return desc.is_container if desc else False

class AssetsOut(SQLModel):
    data: List[AssetRead]
    count: int

# ─────────────────────────────────────────────── Bundle ──── #

class BundleBase(SQLModel):
    name: str
    description: Optional[str] = None
    tags: Optional[List[str]] = None

class BundleCreate(BundleBase):
    asset_ids: List[int] = []
    purpose: Optional[str] = None
    bundle_metadata: Optional[Dict[str, Any]] = None
    parent_bundle_id: Optional[int] = None

class BundleUpdate(SQLModel):
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    purpose: Optional[str] = None
    bundle_metadata: Optional[Dict[str, Any]] = None
    parent_bundle_id: Optional[int] = None

class BundleRead(BundleBase):
    id: int
    infospace_id: int
    created_at: datetime
    updated_at: datetime
    asset_count: int
    uuid: str
    user_id: int
    purpose: Optional[str] = None
    bundle_metadata: Optional[Dict[str, Any]] = None
    parent_bundle_id: Optional[int] = None
    child_bundle_count: Optional[int] = None
    sealed: bool = False

    @field_validator("parent_bundle_id", mode="before")
    @classmethod
    def root_to_none(cls, v: Any) -> Optional[int]:
        """Map ROOT (0) to None for API backward compat."""
        return None if v == 0 else v

class BundleMoveRequest(SQLModel):
    parent_bundle_id: Optional[int] = None  # None means move to root level

class BundleHierarchy(SQLModel):
    id: int
    name: str
    description: Optional[str] = None
    asset_count: Optional[int] = None
    child_bundle_count: Optional[int] = None
    parent_bundle_id: Optional[int] = None
    children: List["BundleHierarchy"] = []

    @field_validator("parent_bundle_id", mode="before")
    @classmethod
    def root_to_none(cls, v: Any) -> Optional[int]:
        return None if v == 0 else v

# ───────────────────────────────────── Annotation Schema ──── #

class AnnotationSchemaBase(SQLModel):
    name: str
    description: Optional[str] = None
    output_contract: Dict[str, Any]
    instructions: Optional[str] = None
    version: str = "1.0"

class AnnotationSchemaCreate(AnnotationSchemaBase):
    field_specific_justification_configs: Optional[Dict[str, FieldJustificationConfig]] = None

class AnnotationSchemaUpdate(SQLModel):
    name: Optional[str] = None
    description: Optional[str] = None
    output_contract: Optional[Dict[str, Any]] = None
    instructions: Optional[str] = None
    version: Optional[str] = None
    field_specific_justification_configs: Optional[Dict[str, FieldJustificationConfig]] = None
    is_active: Optional[bool] = None

class AnnotationSchemaRead(AnnotationSchemaBase):
    id: int
    uuid: str
    infospace_id: int
    user_id: int
    created_at: datetime
    updated_at: datetime
    field_specific_justification_configs: Optional[Dict[str, FieldJustificationConfig]] = None
    annotation_count: Optional[int] = None
    is_active: bool
    # The head revision: ``output_contract`` and ``instructions`` are this one.
    revision: int = 1

    @computed_field  # type: ignore[misc]
    @property
    def schema_map(self) -> SchemaMap:
        """The contract's resolved meaning — shapes, entity paths, ``x-ref``
        vocabularies, canon ties, time/place candidates.

        Computed, never stored: it is a pure function of ``output_contract``,
        so there is no invalidation to get wrong when a schema is edited.
        Serving it means the frontend picker, the graph projection, and the
        companion all read one answer instead of re-deriving three.

        A contract with a cyclic ``x-ref`` yields an empty map rather than
        500-ing the read — the editor already blocks cycles on save, so one
        reaching this point is corrupt data, and a schema listing must not go
        down because a single row is malformed.
        """
        try:
            return schema_map_for(self.output_contract)
        except SchemaRefCycleError:
            logger.warning(
                "AnnotationSchemaRead: cyclic x-ref in schema %s — serving empty map",
                getattr(self, "id", "?"),
            )
            return SchemaMap()

class AnnotationSchemasOut(SQLModel):
    data: List[AnnotationSchemaRead]
    count: int

# ───────────────────────────────────── Annotation Run ──── #

class AnnotationRunBase(SQLModel):
    name: str
    description: Optional[str] = None
    configuration: Dict[str, Any] = {}
    include_parent_context: bool = False
    context_window: int = 0
    views_config: Optional[List[Dict[str, Any]]] = None
    # The run's declared coordinate frame — the canon(s) curation resolves into.
    # Explicit declaration replaces the implicit infospace-default fallback.
    canon_ids: List[int] = []
    # "Resolve into canon" mode — settled-only curation + staged proposals. Toggled
    # via POST /runs/{id}/action/resolve-into-canon; exposed here so the UI reflects it.
    resolve_into_canon: bool = False

    @field_validator("views_config", mode="before")
    @classmethod
    def _normalise_views_config(cls, v: Any) -> Any:
        """Tolerate legacy storage shapes for ``views_config``.

        Historically a run carried a ``list[DashboardConfig]`` so the dashboard
        page could host multiple views. The frontend collapsed to a single
        dashboard in practice and some runs got persisted as a bare
        ``DashboardConfig`` dict (``{panels: [...]}``) instead of the list.
        Normalise on read so pydantic doesn't blow up the runs list endpoint
        when it encounters a row with the dict shape. The dashboard config is
        always wrapped in a single-element list — matching what new writes do.
        """
        if v is None:
            return v
        if isinstance(v, dict):
            return [v]
        return v

class AnnotationRunCreate(AnnotationRunBase):
    schema_ids: List[int]
    target_asset_ids: Optional[List[int]] = None
    target_bundle_id: Optional[int] = None
    source_bundle_id: Optional[int] = None  # The bundle a live run watches (its subtree)
    live: Optional[bool] = False  # Keep the run live: reconcile new content in scope
    follow_on_version_change: Optional[bool] = False  # Re-annotate when content version changes
    # ═══ RUN TYPE ═══
    run_type: Optional[str] = "one_off"  # one_off | flow_step
    flow_execution_id: Optional[int] = None  # If created by a Flow
    tags: Optional[List[str]] = None
    # ═══ GRAPH ═══
    graph_config: Optional[Dict[str, Any]] = None  # {graph_id, entity_merges, ...}
    # ═══ LEGACY TRIGGER TRACKING (kept for backwards compatibility) ═══
    trigger_type: Optional[str] = "manual"  # AnnotationRunTrigger value
    trigger_context: Optional[Dict[str, Any]] = None
    pipeline_execution_id: Optional[int] = None
    triggered_by_source_id: Optional[int] = None

class AnnotationRunUpdate(SQLModel):
    name: Optional[str] = None
    description: Optional[str] = None
    configuration: Optional[Dict[str, Any]] = None
    include_parent_context: Optional[bool] = None
    context_window: Optional[int] = None
    views_config: Optional[List[Dict[str, Any]]] = None
    graph_config: Optional[Dict[str, Any]] = None
    is_favorite: Optional[bool] = None
    live: Optional[bool] = None  # Toggle watching on/off for an existing run
    canon_ids: Optional[List[int]] = None  # Re-declare the run's canon frame

class RunReading(SQLModel):
    """A model a run read with before the one it reads with now
    (`annotation.plan.read_with`)."""
    provider: Optional[str] = None  # None: the run followed the saved selection
    model: Optional[str] = None
    until: datetime
    by: Optional[int] = None  # who moved the run on from it


class RunModel(SQLModel):
    """The model a run is to read with. Left empty, the run follows the saved
    selection for annotation."""
    provider: Optional[str] = None
    model: Optional[str] = None

    @model_validator(mode="after")
    def _a_model_names_its_endpoint(self) -> "RunModel":
        # A model name alone is not unique across endpoints.
        if self.model and not self.provider:
            raise ValueError("A model is pinned together with its provider.")
        return self


class AnnotationRunRead(AnnotationRunBase):
    id: int
    uuid: str
    infospace_id: int
    user_id: int
    status: RunStatus
    run_type: str = "one_off"  # one_off | flow_step
    flow_execution_id: Optional[int] = None
    tags: Optional[List[str]] = None
    created_at: datetime
    updated_at: datetime
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    error_message: Optional[str]
    annotation_count: Optional[int] = None
    # Root assets in the run's scope — the ledger's ``in_scope``. None when the
    # run has no scope of its own, or counts were not asked for.
    asset_count: Optional[int] = None
    schema_ids: Optional[List[int]] = None
    is_favorite: bool = False
    # ═══ TRIGGER TRACKING ═══
    trigger_type: str = "manual"
    trigger_context: Optional[Dict[str, Any]] = Field(default_factory=dict)
    pipeline_execution_id: Optional[int] = None
    triggered_by_source_id: Optional[int] = None
    source_bundle_id: Optional[int] = None  # The bundle a live run watches (its subtree)
    live: bool = False  # When true + status=completed, the run is "watching" for new content
    graph_config: Optional[Dict[str, Any]] = None  # Graph configuration for Knowledge Graph schemas
    # ═══ PROGRESS ═══
    progress_total: Optional[int] = None
    progress_current: Optional[int] = None
    # Earlier readings, oldest first. The model in effect is the pin in
    # `configuration`; it began where the last of these ended.
    trail: List[RunReading] = []


class AnnotationRunsOut(SQLModel):
    data: List[AnnotationRunRead]
    count: int


class RunLedgerSummary(SQLModel):
    """Where a run's scope stands, counted in root assets (see `annotation.ledger`)."""
    in_scope: Optional[int] = None  # None: the run has no scope of its own
    queued: int
    annotated: int
    failed: int
    annotations: int
    per_schema: Dict[int, int]
    last_annotated_at: Optional[datetime] = None


class RunLedgerAsset(SQLModel):
    id: int
    title: str
    kind: AssetKind
    status: Literal["queued", "success", "failed"]
    # When it entered where it is: arrived (queued), or was read (annotated).
    at: Optional[datetime] = None


class RunLedgerAssets(SQLModel):
    items: List[RunLedgerAsset]
    total: int


class RunContinued(SQLModel):
    """What asking a run to continue did (`annotation.tasks.reconcile`):
    handed back from a worker that died, dispatched again, re-pended for new
    content, tried again after it failed — or nothing, because it is already
    moving or has nothing left."""
    verdict: Optional[Literal["reclaimed", "dispatched", "repended", "restarted"]] = None
    run: AnnotationRunRead

class RunSchemaState(SQLModel):
    """One schema as a run reads it (`annotation/drafts.py`, `revisions.py`)."""
    schema_id: int
    name: str
    reads: int
    """The revision the run reads through."""
    head: int
    pinned: bool
    """The run keeps to ``reads`` while the head moves on."""
    outdated: int
    """The run's annotations made under another revision than ``reads``."""
    draft: Optional[AnnotationSchemaRead] = None
    """The run's draft of the schema, if it has one."""


class RunSchemas(SQLModel):
    schemas: List[RunSchemaState]
    trial: Optional[AnnotationRunRead] = None
    """The run that reads chosen assets through the drafts, while there are any."""


class TrialRequest(SQLModel):
    asset_ids: List[int] = Field(min_length=1, max_length=50)


class DraftAdopted(SQLModel):
    rev: int
    """The revision the run reads now."""
    annotations: int
    """Trial reads that became the run's."""
    pinned: int
    """Other runs kept on the revision they read."""

# ───────────────────────────────────── Annotation Result ──── #

class AnnotationBase(SQLModel):
    value: Dict[str, Any]
    status: ResultStatus = ResultStatus.SUCCESS
    event_timestamp: Optional[datetime] = None
    region: Optional[Dict[str, Any]] = None
    links: Optional[List[Dict[str, Any]]] = None

class AnnotationCreate(AnnotationBase):
    asset_id: int
    schema_id: int
    run_id: int

class AnnotationUpdate(SQLModel):
    value: Optional[Dict[str, Any]] = None
    status: Optional[ResultStatus] = None
    event_timestamp: Optional[datetime] = None
    region: Optional[Dict[str, Any]] = None
    links: Optional[List[Dict[str, Any]]] = None

class AnnotationRead(AnnotationBase):
    id: int
    uuid: str
    asset_id: int
    schema_id: int
    # The schema revision this value was extracted under.
    schema_rev: int = 1
    run_id: int
    infospace_id: int
    user_id: int
    timestamp: datetime
    created_at: datetime
    updated_at: datetime

class AnnotationRetryRequest(SQLModel):
    """Request payload for retrying a single annotation with optional custom prompt."""
    custom_prompt: Optional[str] = Field(
        default=None, 
        description="Optional additional guidance or prompt override for this specific retry"
    )

class AnnotationsOut(SQLModel):
    data: List[AnnotationRead]
    count: int

# ───────────────────────────────────── Justification ──── #

class JustificationBase(SQLModel):
    field_name: Optional[str] = None
    reasoning: Optional[str] = None
    evidence_payload: Optional[Dict[str, Any]] = {}
    model_name: Optional[str] = None
    score: Optional[float] = None

class JustificationCreate(JustificationBase):
    annotation_id: int

class JustificationRead(JustificationBase):
    id: int
    annotation_id: int
    created_at: datetime

# ─────────────────────────────────────── Search ──── #
# SearchResultOut stays for legacy consumers; SearchRequest/SearchResultsOut
# are gone with the bare GET /search route.
class SearchResultOut(SQLModel):
    title: str
    url: str
    content: str
    score: Optional[float] = None
    raw: Optional[Dict[str, Any]] = None


# ───────────────────────────────────────────── Package ──── #

class PackageBase(SQLModel):
    name: str
    description: Optional[str] = None

class PackageCreate(PackageBase):
    asset_ids: List[int] = []
    schema_ids: List[int] = []
    run_ids: List[int] = []

class PackageRead(PackageBase):
    id: int
    infospace_id: int
    created_at: datetime

class CreatePackageFromRunRequest(SQLModel):
    name: str
    description: Optional[str] = None

# ───────────────────────────────────── Shareable Links ──── #

class ShareableLinkBase(SQLModel):
    name: Optional[str] = None
    permission_level: PermissionLevel = PermissionLevel.READ_ONLY
    is_public: bool = False
    expiration_date: Optional[datetime] = None
    max_uses: Optional[int] = None

class ShareableLinkCreate(ShareableLinkBase):
    resource_type: ResourceType
    resource_id: int

class ShareableLinkUpdate(SQLModel):
    name: Optional[str] = None
    permission_level: Optional[PermissionLevel] = None
    is_public: Optional[bool] = None
    expiration_date: Optional[datetime] = None
    max_uses: Optional[int] = None

class ShareableLinkRead(ShareableLinkBase):
    id: int
    token: str
    user_id: int
    resource_type: ResourceType
    resource_id: int
    use_count: int
    created_at: datetime
    infospace_id: Optional[int] = None

    @computed_field  # type: ignore[misc]
    @property
    def share_url(self) -> str:  # noqa: D401
        return f"/share/{self.token}"

class ShareableLinkStats(SQLModel):
    total_links: int
    active_links: int
    expired_links: int
    links_by_resource_type: Dict[str, int]
    most_shared_resources: List[Dict[str, Any]]
    most_used_links: List[Dict[str, Any]]

# ──────────────────────────────────────── Search History ──── #

class SearchHistoryBase(SQLModel):
    query: str
    filters: Optional[Dict[str, Any]] = None
    result_count: Optional[int] = None

class SearchHistoryCreate(SearchHistoryBase):
    pass

class SearchHistoryRead(SearchHistoryBase):
    id: int
    user_id: int
    timestamp: datetime

SearchHistoryOut = SearchHistoryRead # Alias for route consistency

class SearchHistoriesOut(SQLModel):
    data: List[SearchHistoryRead]
    count: int

class SourceCreateRequest(SourceBase):
    """Request to create a source with optional streaming configuration."""
    target_bundle_id: Optional[int] = None
    target_bundle_name: Optional[str] = None
    # ═══ STREAMING CONFIGURATION ═══
    is_active: Optional[bool] = False
    poll_interval_seconds: Optional[int] = 300
    output_bundle_id: Optional[int] = None
    max_poll_failures: Optional[int] = None

# --- New Models for Provider Discovery ---
class ProviderModel(SQLModel):
    name: str
    description: Optional[str] = None
    # Add other metadata like context window size, etc. in the future

class ProviderInfo(SQLModel):
    provider_name: str
    models: List[ProviderModel]

class ProviderListResponse(SQLModel):
    providers: List[ProviderInfo]

# ================================================================================================
# CHUNKING SCHEMAS
# ================================================================================================

class ChunkAssetRequest(SQLModel):
    strategy: str = "token"
    chunk_size: int = 512
    chunk_overlap: int = 50
    overwrite_existing: bool = False

class ChunkAssetsRequest(SQLModel):
    asset_ids: Optional[List[int]] = None
    asset_kinds: Optional[List[str]] = None  # String representation of AssetKind
    infospace_id: Optional[int] = None
    strategy: str = "token"
    chunk_size: int = 512
    chunk_overlap: int = 50
    overwrite_existing: bool = False

class ChunkingResultResponse(SQLModel):
    message: str
    asset_id: int
    chunks_created: int
    strategy_used: str
    strategy_params: Dict[str, Any]

class ChunkingStatsResponse(SQLModel):
    total_chunks: int
    total_characters: Optional[int] = 0
    average_chunk_size: Optional[float] = 0.0
    assets_with_chunks: Optional[int] = 0
    strategies_used: Optional[Dict[str, int]] = {}

class AssetChunkBase(SQLModel):
    asset_id: int
    chunk_index: int
    text_content: str
    chunk_metadata: Optional[Dict[str, Any]] = {}

class AssetChunkRead(AssetChunkBase):
    id: int
    created_at: datetime

# ================================================================================================
# EMBEDDING SCHEMAS
# ================================================================================================

class EmbeddingModelBase(SQLModel):
    name: str
    provider: str  # Using str instead of enum for flexibility
    dimension: int
    description: Optional[str] = None
    config: Optional[Dict[str, Any]] = {}
    max_sequence_length: Optional[int] = None

class EmbeddingModelCreate(EmbeddingModelBase):
    pass

class EmbeddingModelRead(EmbeddingModelBase):
    id: int
    is_active: bool
    created_at: datetime
    updated_at: datetime
    embedding_time_ms: Optional[float] = None

class EmbeddingGenerateRequest(SQLModel):
    chunk_ids: List[int]
    model_name: str
    provider: str

class EmbeddingSearchRequest(SQLModel):
    query_text: str
    model_name: str
    provider: str
    limit: int = 10
    distance_threshold: float = 1.0
    distance_function: str = "cosine"  # cosine, l2, inner_product

class EmbeddingSearchResult(SQLModel):
    chunk_id: int
    asset_id: int
    text_content: Optional[str]
    distance: float
    similarity: Optional[float] = None

class EmbeddingSearchResponse(SQLModel):
    query_text: str
    results: List[EmbeddingSearchResult]
    model_name: str
    distance_function: str

class EmbeddingStatsResponse(SQLModel):
    model_id: int
    model_name: str
    provider: str
    dimension: int
    embedding_count: int
    table_size: str
    avg_embedding_time_ms: Optional[float] = None
# --- End of New Models ---

# ─────────────────────────────────────────── Pagination ──── #

class Paginated(SQLModel):
    data: List[Any]
    count: int

# DatasetPackageSummary and related utility models
class DatasetPackageFileManifestItem(SQLModel):
    filename: str
    original_collection_uuid: Optional[str] = None
    original_collection_id: Optional[int] = None
    type: Optional[str] = None
    linked_asset_uuid: Optional[str] = None

class DatasetPackageEntitySummary(SQLModel):
    entity_uuid: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None

class DatasetPackageSummary(SQLModel):
    package_metadata: Dict[str, Any]
    dataset_details: DatasetPackageEntitySummary
    record_count: int = 0
    annotation_results_count: int = 0
    included_schemas: List[DatasetPackageEntitySummary] = []
    included_runs: List[DatasetPackageEntitySummary] = []
    linked_collections_summary: List[DatasetPackageEntitySummary] = []
    source_files_manifest: List[DatasetPackageFileManifestItem] = []

# ───────────────────────────────────────────── Dataset ──── #

class DatasetBase(SQLModel):
    name: str
    description: Optional[str] = None

class DatasetCreate(DatasetBase):
    asset_ids: List[int] = []

class DatasetUpdate(SQLModel):
    name: Optional[str] = None
    description: Optional[str] = None
    asset_ids: Optional[List[int]] = None

class DatasetRead(DatasetBase):
    id: int
    infospace_id: int
    asset_ids: Optional[List[int]] = None
    created_at: datetime
    entity_uuid: str
    user_id: int
    updated_at: datetime

# Paginated wrapper for datasets
class DatasetsOut(SQLModel):
    data: List[DatasetRead]
    count: int

# --- Pre-configured Types for Evidence Payloads --- #
class BoundingBox(SQLModel):
    x: float # Normalized coordinate (0.0 to 1.0)
    y: float # Normalized coordinate (0.0 to 1.0)
    width: float # Normalized (0.0 to 1.0)
    height: float # Normalized (0.0 to 1.0)
    label: Optional[str] = None # Optional label for the box itself

class TextSpanEvidence(SQLModel):
    asset_uuid: Optional[str] = None # UUID of the asset (e.g., parent or a specific child PDF page)
    start_char_offset: Optional[int] = None  # Optional - LLMs unreliable at providing accurate offsets
    end_char_offset: Optional[int] = None    # Optional - LLMs unreliable at providing accurate offsets
    text_snippet: str # The actual referenced text

class ImageRegionEvidence(SQLModel):
    asset_uuid: str # UUID of the specific image Asset
    bounding_box: BoundingBox

class AudioSegmentEvidence(SQLModel):
    asset_uuid: str # UUID of the specific audio Asset
    start_time_seconds: float
    end_time_seconds: float

# --- Updated JustificationSubModel --- #
class JustificationSubModel(SQLModel):
    reasoning: Optional[str] = None
    # Specific evidence types
    text_spans: Optional[List[TextSpanEvidence]] = None
    image_regions: Optional[List[ImageRegionEvidence]] = None
    audio_segments: Optional[List[AudioSegmentEvidence]] = None
    # Fallback for any other structured evidence or less common types
    additional_evidence: Optional[Dict[str, Any]] = Field(default_factory=dict)
    # evidence_payload: Optional[Dict[str, Any]] = Field(default_factory=dict) # Deprecated in favor of specific types

# End of new models

# ────────────────────────────────────────── Public Sharing Previews ──── #

class AssetPreview(SQLModel):
    """A lightweight public representation of an Asset."""
    id: int
    title: str
    kind: AssetKind
    created_at: datetime
    updated_at: datetime
    text_content: Optional[str] = None
    blob_path: Optional[str] = None
    facets: Optional[Dict[str, Any]] = None
    file_info: Optional[Dict[str, Any]] = None
    children: List["AssetPreview"] = []
    
    @computed_field
    @property
    def is_container(self) -> bool:
        """Helper to know if this asset might have children (e.g., PDF, CSV)."""
        return self.kind in {
            AssetKind.CSV,
            AssetKind.PDF,
            AssetKind.MBOX,
            AssetKind.WEB,
            AssetKind.ARTICLE,
        }

class BundlePreview(SQLModel):
    """A lightweight public representation of a Bundle."""
    id: int
    name: str
    description: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    assets: List[AssetPreview]

class AnnotationRunPreview(SQLModel):
    """Preview model for shared annotation runs."""
    id: int
    uuid: str
    name: str
    description: Optional[str] = None
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None
    views_config: Optional[List[Dict[str, Any]]] = None
    configuration: Dict[str, Any] = {}
    annotation_count: int = 0
    target_schemas: List[Dict[str, Any]] = []  # Schema summaries
    annotations: List[Dict[str, Any]] = []  # Annotation results

class SharedResourcePreview(SQLModel):
    """The complete public-facing model for a shared resource view."""
    resource_type: ResourceType
    name: str
    description: Optional[str] = None
    content: Union[AssetPreview, BundlePreview, AnnotationRunPreview]

# AnalysisAdapter schemas — REMOVED (replaced by annotation/query.py AnnotationQuery)

# ─────────────────────────────────────────────────────────── Backup Schemas ──── #

class InfospaceBackupBase(SQLModel):
    name: str
    description: Optional[str] = None
    expires_at: Optional[datetime] = None

class InfospaceBackupCreate(InfospaceBackupBase):
    backup_type: Optional[str] = "manual"  # BackupType enum as string
    include_sources: bool = True
    include_schemas: bool = True
    include_runs: bool = True
    include_datasets: bool = True
    include_annotations: bool = True

class InfospaceBackupUpdate(SQLModel):
    name: Optional[str] = None
    description: Optional[str] = None
    is_shareable: Optional[bool] = None
    expires_at: Optional[datetime] = None

class InfospaceBackupRead(InfospaceBackupBase):
    id: int
    uuid: str
    infospace_id: int
    user_id: int
    backup_type: str
    storage_path: str
    file_size_bytes: Optional[int] = None
    content_hash: Optional[str] = None
    included_sources: int = 0
    included_assets: int = 0
    included_schemas: int = 0
    included_runs: int = 0
    included_datasets: int = 0
    status: str  # BackupStatus enum as string
    error_message: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None
    is_shareable: bool = False
    share_token: Optional[str] = None

    @computed_field  # type: ignore[misc]
    @property
    def is_expired(self) -> bool:
        """Check if backup has expired."""
        if not self.expires_at:
            return False
        
        # Handle timezone-naive datetime from database by treating it as UTC
        expires_at = self.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        
        return datetime.now(timezone.utc) > expires_at

    @computed_field  # type: ignore[misc]
    @property
    def is_ready(self) -> bool:
        """Check if backup is ready for use."""
        return self.status == "completed" and not self.is_expired

    @computed_field  # type: ignore[misc]
    @property
    def download_url(self) -> Optional[str]:
        """Generate download URL if backup is shareable."""
        if self.is_shareable and self.share_token:
            return f"{settings.API_V1_STR}/backups/download/{self.share_token}"
        return None

class InfospaceBackupsOut(SQLModel):
    data: List[InfospaceBackupRead]
    count: int

class BackupRestoreRequest(SQLModel):
    backup_id: int
    target_infospace_name: Optional[str] = None  # If different from original
    conflict_strategy: str = "skip"  # How to handle conflicts during restore

class BackupShareRequest(SQLModel):
    backup_id: int
    is_shareable: bool = True
    expiration_hours: Optional[int] = None  # Hours until share link expires


# ==================== USER BACKUP SCHEMAS ====================

class UserBackupBase(SQLModel):
    name: str
    description: Optional[str] = None
    backup_type: str = "user"

class UserBackupCreate(UserBackupBase):
    target_user_id: int
    expires_at: Optional[datetime] = None

class UserBackupUpdate(SQLModel):
    name: Optional[str] = None
    description: Optional[str] = None
    is_shareable: Optional[bool] = None

class UserBackupRead(UserBackupBase):
    id: int
    uuid: str
    target_user_id: int
    created_by_user_id: int
    backup_type: str
    storage_path: str
    file_size_bytes: Optional[int] = None
    content_hash: Optional[str] = None
    included_infospaces: int = 0
    included_assets: int = 0
    included_schemas: int = 0
    included_runs: int = 0
    included_annotations: int = 0
    included_datasets: int = 0
    status: str
    error_message: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None
    is_shareable: bool = False
    share_token: Optional[str] = None
    is_expired: bool
    is_ready: bool

    @computed_field
    @property
    def download_url(self) -> Optional[str]:
        """Generate download URL if shareable."""
        if self.is_shareable and self.share_token:
            return f"{settings.API_V1_STR}/user-backups/download/{self.share_token}"
        return None

class UserBackupsOut(SQLModel):
    data: List[UserBackupRead]
    count: int

class UserBackupRestoreRequest(SQLModel):
    backup_id: int
    target_user_email: Optional[str] = None  # If restoring to different user
    conflict_strategy: str = "skip"  # How to handle conflicts during restore

class UserBackupShareRequest(SQLModel):
    backup_id: int
    is_shareable: bool = True
    expiration_hours: Optional[int] = None  # Hours until share link expires


# ─────────────────────────────────────────── Chat & AI Conversation ──── #

class ChatMessage(SQLModel):
    """Individual message in a conversation."""
    role: str  # "system", "user", "assistant"
    content: str
    # Tool turn carriers — populated on assistant messages so the route can splice
    # tool_use/tool_result blocks back into the provider's native message shape on
    # subsequent turns. Without these, the LLM sees only the assistant's final text
    # and the rich tool data it produced/consumed earlier in the turn is lost.
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_executions: Optional[List[Dict[str, Any]]] = None

    @property
    def has_content(self) -> bool:
        """Check if message has non-empty content."""
        return bool(self.content and self.content.strip())

class ChatRequest(SQLModel):
    """Request for intelligence analysis chat."""
    messages: List[ChatMessage]
    model_name: str
    provider_name: Optional[str] = None
    infospace_id: int
    stream: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    thinking_enabled: bool = False
    tools_enabled: bool = True  # Enable/disable tool calls (default: True for backward compatibility)
    max_tool_iterations: Optional[int] = None  # Cap on the agentic tool loop per turn (default 20, up to 100); browse→load→act workflows raise it
    current_route: Optional[str] = None  # The page the user is on (e.g. "/hq/infospaces/annotation-runner") — lets the operator ground navigation in where you already are
    current_focus: Optional[Dict[str, Any]] = None  # The entity the user has open/focused, e.g. {"kind":"run","id":4752,"name":"Epstein Files — Live Monitor"} — lets the operator act on "this run/bundle" without asking which
    tools: Optional[List[Dict[str, Any]]] = None  # Tools to use for the chat
    response_format: Optional[Dict[str, Any]] = None  # JSON schema for structured output
    api_keys: Optional[Dict[str, str]] = None  # Runtime API keys for providers (e.g., {"tavily": "key", "openai": "key"})
    conversation_id: Optional[int] = None  # Optional: Save messages to this conversation
    auto_save: bool = False  # Optional: Automatically save messages to conversation history
    # UI-specific fields for preserving display state
    display_content: Optional[str] = None  # Original user input without XML formatting
    context_assets: Optional[List[Dict[str, Any]]] = None  # Assets attached as context
    context_depth: Optional[str] = None  # Context depth level: 'titles', 'previews', 'full'
    # Image attachments for vision models
    image_asset_ids: Optional[List[int]] = None  # Asset IDs of images to include in the conversation
    # Agent persona — selects which system prompt + MCP tool subset to load.
    # The browse-all operator is the only persona; 'intelligence' is a legacy
    # alias for it. The run-scoped Dossier and Formula personas were retired
    # along with hand-authored formulas.
    agent: Optional[str] = None  # 'operator' | 'intelligence' (legacy alias)
    # Optional run the chat is scoped to. Tools take run_id explicitly; this
    # lets the system prompt scope itself and surface defaults for tool calls.
    run_id: Optional[int] = None

class ChatResponse(SQLModel):
    """Response from intelligence analysis chat."""
    content: str
    model_used: str
    usage: Optional[Dict[str, Any]] = None  # Changed from Dict[str, int] to handle complex usage objects
    tool_calls: Optional[List[Dict[str, Any]]] = None  # More flexible typing for tool calls
    tool_executions: Optional[List[Dict[str, Any]]] = None  # History of executed tools with structured results
    thinking_trace: Optional[str] = None
    finish_reason: Optional[str] = None

class ToolCallRequest(SQLModel):
    """Request to execute a tool call."""
    tool_name: str
    arguments: Dict[str, Any]
    infospace_id: int

class ModelInfo(SQLModel):
    """Information about a language model."""
    name: str
    provider: str
    description: Optional[str] = None
    supports_structured_output: bool = False
    supports_tools: bool = False
    supports_streaming: bool = False
    supports_thinking: bool = False
    supports_multimodal: bool = False
    max_tokens: Optional[int] = None
    context_length: Optional[int] = None

class ModelListResponse(SQLModel):
    """Response listing available models."""
    models: List[ModelInfo]
    providers: List[str]


# ─────────────────────────────────────────── Chat Conversations & History ──── #
# Re-exported from conversational_intelligence domain
from app.api.modules.conversational_intelligence.schemas import (
    ChatConversationMessageBase,
    ChatConversationMessageCreate,
    ChatConversationMessageRead,
    ChatConversationBase,
    ChatConversationCreate,
    ChatConversationUpdate,
    ChatConversationRead,
    ChatConversationWithMessages,
    ChatConversationsOut,
    AddMessageToConversationRequest,
)

# ─────────────────────────────────────────────── MCP Tool Responses ──── #

class BaseToolResponse(SQLModel):
    """Base response schema for MCP tools, following existing response patterns."""
    message: str
    status: str = "success"

class SearchAssetsResponse(BaseToolResponse):
    """Structured response for search_assets tool."""
    assets: List[AssetRead]
    total_found: int
    search_method: str
    query: str

class AnalyzeAssetsResponse(BaseToolResponse):
    """Structured response for analyze_assets tool."""
    run_id: int
    run_name: str
    assets_analyzed: int

class SearchAndIngestResponse(BaseToolResponse):
    """Structured response for search_and_ingest tool."""
    query: str
    provider: str
    results_processed: int
    assets_created: int
    asset_ids: List[int]
    bundle_id: Optional[int] = None
    scrape_content: bool
    search_results: Optional[List[Dict[str, Any]]] = None  # Raw search results (Asset-compatible format)

class DiscoverRSSFeedsResponse(BaseToolResponse):
    """Structured response for discover_rss_feeds tool."""
    country: Optional[str] = None
    category: Optional[str] = None
    feeds_found: int
    feeds: List[Dict[str, Any]]

class IngestRSSFeedsResponse(BaseToolResponse):
    """Structured response for ingest_rss_feeds tool."""
    country: str
    category_filter: Optional[str] = None
    max_feeds: int
    max_items_per_feed: int
    assets_created: int
    asset_ids: List[int]
    bundle_id: Optional[int] = None

class CurateAssetFragmentResponse(BaseToolResponse):
    """Structured response for curate_asset_fragment tool."""
    asset_id: int
    fragment_key: str
    fragment_value: str

# Elicitation schemas for clarifying questions
class SearchClarificationRequest(SQLModel):
    """Schema for eliciting search clarification."""
    search_type: str = Field(description="Type of search to perform", default="web")
    max_results: int = Field(description="Maximum number of results", default=10, ge=1, le=50)
    include_domains: Optional[List[str]] = Field(description="Specific domains to include", default=None)
    exclude_domains: Optional[List[str]] = Field(description="Domains to exclude", default=None)
    scrape_content: bool = Field(description="Whether to scrape full content from URLs", default=True)
    bundle_id: Optional[int] = Field(description="Bundle ID to add results to", default=None)

class AnalysisClarificationRequest(SQLModel):
    """Schema for eliciting analysis clarification."""
    schema_id: Optional[int] = Field(description="Annotation schema ID to use", default=None)
    custom_instructions: Optional[str] = Field(description="Custom analysis instructions", default=None)
    include_context: bool = Field(description="Include parent asset context", default=False)
    context_window: int = Field(description="Context window size", default=0, ge=0, le=10000)

# ─────────────────────────────────────────────────────────── File Tree ──── #

class TreeNodeType(str, enum.Enum):
    """Type of node in the file tree."""
    BUNDLE = "bundle"
    ASSET = "asset"
    VIRTUAL_FOLDER = "virtual_folder"

class TreeNode(SQLModel):
    """Minimal representation of a tree node for efficient tree rendering."""
    id: str  # Format: "bundle-123" or "asset-456" (vfolder nav dropped — folders are bundles)
    type: TreeNodeType
    name: str
    path_prefix: Optional[str] = None  # For virtual folders: blob_path prefix (e.g. "data_set_1/politics")
    
    # Optional fields based on type
    kind: Optional[AssetKind] = None  # For assets
    is_container: Optional[bool] = None  # For assets that can have children
    children_count: Optional[int] = None  # Total immediate children count
    has_children: bool = False  # Quick flag for expandable nodes
    parent_id: Optional[str] = None  # For nested items
    
    # Metadata
    updated_at: datetime
    created_at: Optional[datetime] = None
    asset_count: Optional[int] = None  # For bundles
    child_bundle_count: Optional[int] = None  # For bundles
    
    # Sealed status for bundles
    sealed: Optional[bool] = None

    # Processing status for assets
    processing_status: Optional[ProcessingStatus] = None

    # Tags
    tags: Optional[List[str]] = None
    
    # Stub flag for assets
    stub: Optional[bool] = None
    
    # Facets and file_info (for CSV rows and other special types)
    facets: Optional[Dict[str, Any]] = None
    file_info: Optional[Dict[str, Any]] = None
    
    # Rich preview data (CSV structure, bundle summary, etc.)
    preview: Optional[Dict[str, Any]] = None
    
    # Activity indicators (for bundles)
    has_active_sources: Optional[bool] = None  # Receives from active streams
    active_source_count: Optional[int] = None  # Number of active sources
    has_monitors: Optional[bool] = None  # Is monitored for recurring annotation
    monitor_count: Optional[int] = None  # Number of active monitors
    is_pipeline_input: Optional[bool] = None  # Used as input to pipelines
    pipeline_input_count: Optional[int] = None  # Number of pipelines using as input
    is_pipeline_output: Optional[bool] = None  # Receives routed assets from pipelines
    pipeline_output_count: Optional[int] = None  # Number of pipelines routing to this
    
    # Dataset ingestion job status (for bundles being populated by archive extraction)
    has_active_jobs: Optional[bool] = None  # Bundle is being populated by dataset ingestion
    active_job_count: Optional[int] = None  # Number of active ingestion jobs
    job_status: Optional[Dict[str, Any]] = None  # Current job progress details

class TreeResponse(SQLModel):
    """Response containing tree structure."""
    nodes: List[TreeNode]
    total_bundles: int
    total_assets: int
    total_nodes: int

class TreeChildrenRequest(SQLModel):
    """Request for fetching children of a node."""
    parent_id: str  # Format: "bundle-123" or "asset-456"
    skip: int = 0
    limit: int = 100

class TreeChildrenResponse(SQLModel):
    """Response containing children of a node."""
    parent_id: str
    children: List[TreeNode]
    total_children: int
    has_more: bool


