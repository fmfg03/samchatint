#!/usr/bin/env python3
"""
Copa Telmex - Web Dashboard
FastAPI application to view teams, players, and OCR registrations.

Usage:
    systemctl restart samchat-gastos.service

Then visit: http://localhost:8000
"""

import copy
import io
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import secrets
from html import escape
from pathlib import Path
from datetime import datetime, date, timedelta, timezone
from typing import List, Optional, Dict, Any, Tuple, Iterable
from urllib.parse import urlparse
from urllib.parse import quote, unquote
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

# Load environment variables from .env file
from dotenv import load_dotenv

_env_file = (os.getenv("SAMCHAT_ENV_FILE") or "").strip()
if _env_file:
    load_dotenv(_env_file, override=True)
else:
    load_dotenv()

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
import uvicorn

# Add src to path
sys.path.insert(0, str(Path(__file__).parent / "src"))

from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy import delete, func, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import aliased, selectinload
from devnous.copa_telmex.batch_admission import (
    BatchAdmissionError,
    admission_receipt as build_batch_admission_receipt,
    validate_manifest as validate_batch_admission_manifest,
)
from devnous.copa_telmex.batch_upload_staging import (  # noqa: E402
    BatchUploadStorageError,
    StagedUploadFile,
    ensure_private_root as ensure_batch_staging_root,
    initialize_upload_directory,
    load_manifest as load_staged_batch_manifest,
    purge_upload as purge_staged_batch_upload,
    staged_pdf_path,
    staging_root as configured_batch_staging_root,
    store_pdf as store_staged_batch_pdf,
)
from devnous.copa_telmex.database import CopaTelmexDB
from devnous.copa_telmex.draft_versioning import (
    append_draft_version,
    build_draft_authorization_payload,
    build_successor_values,
    insert_pre_authorized_draft_version,
    latest_draft,
)
from devnous.copa_telmex.human_field_governance import (
    approval_rows as build_human_approval_rows,
    build_gate_request as build_human_field_edit_gate_request,
    build_proposal as build_human_field_edit_proposal,
    build_resolution_set,
    decision_row as build_human_field_edit_decision_row,
    ensure_roster_entry_ids,
    execution_rows as build_human_field_execution_rows,
    parent_authorization as human_field_edit_parent_authorization,
    proposal_id_for,
    sha256_binding as human_field_sha256_binding,
)
from devnous.copa_telmex.models import (
    Base,
    Player,
    RegistrationHumanFieldEditProposal,
    RegistrationBatch,
    RegistrationBatchDocument,
    RegistrationBatchUpload,
    RegistrationBatchUploadFile,
    RegistrationOcrFieldDiff,
    RegistrationOcrReprocessDecision,
    RegistrationOcrRun,
    RegistrationPageAppendAttempt,
    RegistrationPageAppendDecision,
    RegistrationPostcommitMutationDecision,
    RegistrationPostcommitMutationExecution,
    RegistrationPostcommitMutationProposal,
    RegistrationReviewAsset,
    RegistrationReviewDraft,
    RegistrationReviewSession,
    Team,
    TeamStaff,
)
from devnous.copa_telmex.page_composition_governance import (
    admitted_asset_rows,
    build_gate_request as build_page_composition_gate_request,
    build_page_append_attempt,
    decision_row as build_page_composition_decision_row,
    existing_page_manifest,
    parent_authorization as page_composition_parent_authorization,
    proposed_page_manifest,
    sha256_binding as page_composition_sha256_binding,
    staged_page_manifest,
)
from devnous.copa_telmex.reprocess_governance import (
    build_gate_request as build_reprocess_gate_request,
    build_ocr_run,
    decision_row as build_reprocess_decision_row,
    parent_authorization as reprocess_parent_authorization,
    public_field_diffs,
    sha256_binding,
)
from devnous.copa_telmex.ctt_report_routes import (
    create_ctt_report_router,
    ctt_reports_url_for_employee,
)
from devnous.copa_telmex.persistence_authority import (
    PersistenceAuthorityDenied,
    issue_registration_persistence_capability,
)
from devnous.copa_telmex.postcommit_governance import (
    PLAYER_EDIT_FIELDS,
    PLAYER_VERIFY_FIELDS,
    TEAM_EDIT_FIELDS,
    build_finality_request as build_postcommit_finality_request,
    build_gate_request as build_postcommit_gate_request,
    changed_fields as postcommit_changed_fields,
    decision_row as build_postcommit_decision_row,
    execution_id_for as postcommit_execution_id_for,
    execution_row as build_postcommit_execution_row,
    issue_postcommit_persistence_capability,
    proposal_id_for as postcommit_proposal_id_for,
    sha256_binding as postcommit_sha256_binding,
    source_evidence_binding as postcommit_source_evidence_binding,
)
from devnous.copa_telmex.registration_governance import (
    RegistrationGovernanceClient,
    RegistrationGovernanceDenied,
    build_preauthorization_request,
    governed_player_row,
)
from devnous.copa_telmex.runtime_controls import (
    REGISTRATION_REVIEW_CANONICAL_INTAKE as RUNTIME_REGISTRATION_REVIEW_CANONICAL_INTAKE,
    REVIEW_ASSET_RETENTION_DAYS as RUNTIME_REVIEW_ASSET_RETENTION_DAYS,
    REVIEW_DRAFT_RETENTION_DAYS as RUNTIME_REVIEW_DRAFT_RETENTION_DAYS,
    REVIEW_PURGE_DRY_RUN as RUNTIME_REVIEW_PURGE_DRY_RUN,
    build_review_pii_path_inventory,
    plan_review_data_retention,
)
from devnous.gastos.routes import (
    admin_router,
    auth_router,
    support_router,
    user_router,
    webhook_router,
    client_executive_router,
    client_reporting_router,
)
try:
    from devnous.gastos.routes import operations_analytics_router
except ImportError:
    operations_analytics_router = None
from devnous.gastos.routes.admin_routes import set_db_session_maker as set_admin_session_maker
from devnous.gastos.routes.webhook_handler import set_db_session_maker as set_webhook_session_maker
try:
    from devnous.sat.sat_background_runner import (
        recover_orphaned_sat_jobs,
        set_session_maker as set_sat_background_session_maker,
        shutdown_background_jobs,
    )
except ImportError:
    async def recover_orphaned_sat_jobs():
        return 0

    def set_sat_background_session_maker(_session_maker):
        return None

    async def shutdown_background_jobs():
        return None
from devnous.gastos.routes.user_routes import set_db_session_maker as set_user_session_maker
from devnous.gastos.routes.auth_routes import set_db_session_maker as set_auth_session_maker
from devnous.gastos.routes.dependencies import (
    get_current_empleado,
    set_db_session_maker as set_dependencies_session_maker,
)
from devnous.gastos.schema_guard import apply_schema_guard, check_schema_health

from samchat.assistant import assistant_router
# Import CFDIReport to ensure table is created
from devnous.gastos.models import CFDIReport  # noqa: F401 - register SQLAlchemy table
from devnous.agents.ocr_agent import OCRAgent
from devnous.agents.ocr_schemas import RegistrationFormExtraction
from devnous.tournaments.core.local_ocr_runner import LocalOCRRunner
from devnous.tournaments.core.ctt_batch_photo_alignment import (  # noqa: E402
    extract_batch_photo,
    parse_batch_slot,
    prepare_batch_page,
)
from devnous.tournaments.core.ocr_integrity import (
    average_hash_hex,
    compute_sha256_hex,
    crop_player_photo,
    hamming_distance_hex,
    hashes_look_duplicate,
    image_has_photo_like_content,
    normalize_ctt_template_image,
    slugify_filename,
)

from devnous.copa_telmex.registration_review_policy import (
    MINIMUM_ELIGIBLE_PLAYERS,
    REGISTRATION_INCIDENTS_SCHEMA_VERSION,
    PHOTO_DUPLICATE_MAX_HASH_DISTANCE,
    _player_has_usable_signal,
    _draft_player_ref,
    _new_registration_incident,
    _append_player_incident,
    _photo_duplicate_incident_type,
    _build_photo_duplicate_incidents,
    _merge_player_incidents,
    _build_registration_incident_policy,
    _split_player_name,
    _parse_birth_date,
    _normalize_curp_for_storage,
    _birth_date_has_two_digit_year,
)
from devnous.copa_telmex.staff_review_routes import register_staff_review_routes
from devnous.copa_telmex.staff_batch_routes import register_staff_batch_routes
from devnous.copa_telmex.staff_batch_public_runtime import (
    configure_batch_review_client,
    close_batch_review_client,
)
from devnous.copa_telmex.staff_review_operations_channel import (
    StaffReviewClientSettings,
    configure_staff_review_client,
    close_staff_review_client,
)
from devnous.tournaments.core.ctt_slot_montage import player_photo_box
from devnous.tournaments.instances.copa_telmex.ctt_canonical_promotion import (
    CanonicalPromotionError,
    promote_canonical_fields,
)
from devnous.tournaments.instances.copa_telmex.ctt_home_operations import (
    build_home_operations_snapshot,
)
from devnous.tournaments.instances.copa_telmex.ctt_review_ui import (
    build_canonical_review_view,
)
from PIL import Image

try:
    import fitz
except ImportError:
    fitz = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


REVIEW_TOURNAMENT_OPTIONS: List[Tuple[str, str]] = [
    ("copa_telmex", "Copa Telmex"),
    ("copa-telmex-2026", "Copa Telmex 2026"),
    ("copa-telmex-2025", "Copa Telmex 2025"),
    ("liga-telmex-2026", "Liga Telmex 2026"),
    ("copa-club-america", "Copa Club America"),
    ("homeless-world-cup", "Homeless World Cup"),
]



def _review_draft_version(draft: Any) -> int:
    return int(getattr(draft, "draft_version", 1) or 1)


def _split_csv_env(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _build_allowed_origins() -> List[str]:
    configured_app_url = (os.getenv("APP_URL") or "").strip()
    app_url = (configured_app_url or "https://sam.chat").rstrip("/")
    parsed = urlparse(app_url)
    hostname = (parsed.hostname or "sam.chat").strip()

    origins = {
        "https://sam.chat",
        "https://www.sam.chat",
    }
    # APP_URL and ALLOWED_APP_ORIGINS are explicit operator configuration.
    # Keep the built-in production defaults HTTPS-only; local HTTP development
    # can still be enabled deliberately through either setting.
    if configured_app_url or parsed.scheme == "https":
        origins.add(app_url)
        origins.add(f"{parsed.scheme or 'https'}://{hostname}")
    origins.update(_split_csv_env(os.getenv("ALLOWED_APP_ORIGINS")))
    return sorted(origin for origin in origins if origin)


def _review_tournament_options(selected_slug: Optional[str] = None) -> List[Dict[str, Any]]:
    selected = (selected_slug or "").strip().lower()
    options: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for value, label in REVIEW_TOURNAMENT_OPTIONS:
        options.append(
            {
                "value": value,
                "label": label,
                "selected": value.lower() == selected,
            }
        )
        seen.add(value.lower())
    if selected and selected not in seen:
        options.insert(
            0,
            {
                "value": selected_slug,
                "label": selected_slug,
                "selected": True,
            }
        )
    return options


def _resolve_dist_dir(*candidates: Path) -> Optional[Path]:
    for candidate in candidates:
        if candidate and candidate.exists():
            return candidate
    return None


def _session_next_target(request: Request, fallback: str = "/assistant") -> str:
    raw_path = (request.url.path or "").strip() or fallback
    if not raw_path.startswith("/"):
        raw_path = fallback
    query = f"?{request.url.query}" if request.url.query else ""
    return f"{raw_path}{query}"


def _has_internal_session(request: Request) -> bool:
    try:
        session = request.session or {}
    except Exception:
        return False
    empleado_id = str(session.get("empleado_id") or "").strip()
    return bool(empleado_id)


def _is_session_empleado_role(request: Request) -> bool:
    """True when the logged-in user has base role ``empleado`` (not admin/coordinador/etc.)."""
    try:
        session = request.session or {}
    except Exception:
        return False
    rol = str(session.get("rol") or "").strip().lower()
    return rol == "empleado"


def _redirect_to_login(request: Request, fallback: str = "/assistant") -> RedirectResponse:
    next_target = _session_next_target(request, fallback=fallback)
    return RedirectResponse(url=f"/login?next={quote(next_target, safe='/%?=&')}", status_code=307)


def _require_session_secret_key() -> str:
    secret = (os.getenv("SESSION_SECRET_KEY") or "").strip()
    if not secret:
        raise RuntimeError("SESSION_SECRET_KEY must be configured before starting samchat-gastos.")
    return secret


PRODUCTION_ENV_VALUES = frozenset({"production", "prod", "live"})


def _samchat_runtime_env() -> str:
    for name in ("SAMCHAT_ENV", "ENVIRONMENT", "APP_ENV", "FASTAPI_ENV"):
        value = (os.getenv(name) or "").strip().lower()
        if value:
            return value
    return ""


def _is_production_runtime() -> bool:
    return _samchat_runtime_env() in PRODUCTION_ENV_VALUES


def _require_database_url_for_runtime() -> str:
    configured_url = (os.getenv("DATABASE_URL") or "").strip()
    if configured_url:
        return configured_url
    if _is_production_runtime():
        raise RuntimeError(
            "DATABASE_URL must be configured before starting samchat-gastos in production mode."
        )
    return "postgresql+asyncpg://copa_user:copa_pass_2025@localhost:5432/copa_telmex"


REVIEW_ALLOWED_SESSION_ROLES = frozenset(
    {"coordinador", "finanzas", "admin", "superadmin", "super_admin"}
)
TEAM_PLAYER_MUTATION_ALLOWED_SESSION_ROLES = REVIEW_ALLOWED_SESSION_ROLES
LEGACY_COPA_DASHBOARD_ALLOWED_SESSION_ROLES = REVIEW_ALLOWED_SESSION_ROLES
REVIEW_SESSION_MAX_FILES = 4
MAX_REVIEW_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_BATCH_PDF_BYTES = 64 * 1024 * 1024
BATCH_UPLOAD_TTL_HOURS_DEFAULT = 24
MAX_REVIEW_IMAGE_PIXELS = 25_000_000
MAX_REVIEW_IMAGE_DIMENSION = 8000
REVIEW_UPLOAD_READ_CHUNK_BYTES = 1024 * 1024
REVIEW_ALLOWED_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".pdf"})
REVIEW_ALLOWED_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def _batch_upload_ttl_hours() -> int:
    try:
        configured = int(
            str(
                os.getenv("CTT_BATCH_UPLOAD_TTL_HOURS")
                or BATCH_UPLOAD_TTL_HOURS_DEFAULT
            ).strip()
        )
    except ValueError:
        configured = BATCH_UPLOAD_TTL_HOURS_DEFAULT
    return configured if configured > 0 else BATCH_UPLOAD_TTL_HOURS_DEFAULT


def _batch_staging_root() -> Path:
    return configured_batch_staging_root(production=_is_production_runtime())


def _canonical_promotion_enabled() -> bool:
    return str(os.getenv("CTT_CANONICAL_PROMOTION") or "off").strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }


REVIEW_ALLOWED_MIME_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "application/pdf"}
)
# Canonical pilot rule: registration-review is the only authorized intake path.
# Legacy OCR bots are non-canonical and must not persist final players without human review.
REGISTRATION_REVIEW_CANONICAL_INTAKE = RUNTIME_REGISTRATION_REVIEW_CANONICAL_INTAKE
REVIEW_ASSET_RETENTION_DAYS = RUNTIME_REVIEW_ASSET_RETENTION_DAYS
REVIEW_DRAFT_RETENTION_DAYS = RUNTIME_REVIEW_DRAFT_RETENTION_DAYS
REVIEW_PURGE_DRY_RUN = RUNTIME_REVIEW_PURGE_DRY_RUN


def _normalized_session_role(request: Request) -> str:
    try:
        session = request.session or {}
    except Exception:
        return ""
    return str(session.get("rol") or "").strip().lower()


def _review_error(
    code: str,
    message: str,
    *,
    status_code: int = 400,
    extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    detail: Dict[str, Any] = {"ok": False, "error": code, "message": message}
    if isinstance(extra, dict):
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _ensure_review_session_mutable(review_session: RegistrationReviewSession) -> None:
    if (
        str(review_session.status or "").strip().lower() == "committed"
        or review_session.committed_at is not None
        or review_session.committed_team_id is not None
    ):
        raise _review_error(
            "session_already_committed",
            "Esta sesión ya fue capturada y no admite más cambios.",
            status_code=409,
        )


def _ensure_review_session_not_rejected(
    review_session: RegistrationReviewSession,
) -> None:
    if str(review_session.status or "").strip().lower() == "rejected":
        raise _review_error(
            "session_rejected",
            "Esta revisión fue rechazada. Modifica o reprocesa el borrador antes de capturar.",
            status_code=409,
        )


def _ensure_registration_review_access(
    request: Request,
    *,
    html_fallback: Optional[str] = None,
) -> Optional[RedirectResponse]:
    if not _has_internal_session(request):
        if html_fallback:
            return _redirect_to_login(request, fallback=html_fallback)
        raise HTTPException(
            status_code=401,
            detail="No has iniciado sesión. Inicia sesión para continuar.",
            headers={"Location": "/login"},
        )

    role = _normalized_session_role(request)
    if role not in REVIEW_ALLOWED_SESSION_ROLES:
        raise HTTPException(
            status_code=403,
            detail="No tienes permisos para operar la precaptura de cédulas.",
        )
    return None


def _ensure_legacy_copa_dashboard_access(
    request: Request,
    *,
    html_fallback: Optional[str] = None,
) -> Optional[RedirectResponse]:
    if not _has_internal_session(request):
        if html_fallback:
            return _redirect_to_login(request, fallback=html_fallback)
        raise HTTPException(
            status_code=401,
            detail="No has iniciado sesión. Inicia sesión para continuar.",
            headers={"Location": "/login"},
        )

    role = _normalized_session_role(request)
    if role not in LEGACY_COPA_DASHBOARD_ALLOWED_SESSION_ROLES:
        raise HTTPException(
            status_code=403,
            detail="No tienes permisos para consultar datos de equipos o jugadores.",
        )
    return None


def _ensure_team_player_mutation_access(request: Request) -> None:
    if not _has_internal_session(request):
        raise HTTPException(
            status_code=401,
            detail="No has iniciado sesión. Inicia sesión para continuar.",
            headers={"Location": "/login"},
        )

    role = _normalized_session_role(request)
    if role not in TEAM_PLAYER_MUTATION_ALLOWED_SESSION_ROLES:
        raise HTTPException(
            status_code=403,
            detail="No tienes permisos para modificar equipos o jugadores.",
        )


async def _read_upload_limited(upload: Any) -> bytes:
    payload = bytearray()
    while True:
        chunk = await upload.read(REVIEW_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        payload.extend(chunk)
        if len(payload) > MAX_REVIEW_UPLOAD_BYTES:
            raise _review_error(
                "file_too_large",
                "El archivo excede el tamaño máximo permitido.",
            )
    return bytes(payload)


async def _batch_pdf_digest(upload: Any) -> str:
    """Hash one uploaded PDF with a separate bounded batch limit."""
    digest = hashlib.sha256()
    total = 0
    await upload.seek(0)
    while True:
        chunk = await upload.read(REVIEW_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_BATCH_PDF_BYTES:
            raise _review_error("file_too_large", "Un PDF del lote excede 64 MB.")
        digest.update(chunk)
    await upload.seek(0)
    return digest.hexdigest()


async def _read_batch_pdf(upload: Any) -> bytes:
    await upload.seek(0)
    payload = await upload.read(MAX_BATCH_PDF_BYTES + 1)
    await upload.seek(0)
    if len(payload) > MAX_BATCH_PDF_BYTES:
        raise _review_error("file_too_large", "Un PDF del lote excede 64 MB.")
    return payload


def _sniff_pdf_bytes(payload: bytes) -> bool:
    return payload[:5] == b"%PDF-"


def _detect_review_extension(filename: str) -> str:
    return (Path(filename or "").suffix or "").strip().lower()


def _validate_review_upload_metadata(upload: Any, payload: bytes) -> str:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise _review_error("invalid_file_type", "El archivo debe tener nombre y extensión válidos.")

    extension = _detect_review_extension(filename)
    if extension not in REVIEW_ALLOWED_EXTENSIONS:
        raise _review_error(
            "invalid_file_type",
            "El archivo debe ser JPG, PNG, WEBP o PDF.",
        )

    content_type = str(getattr(upload, "content_type", "") or "").strip().lower()
    if content_type and content_type not in REVIEW_ALLOWED_MIME_TYPES:
        raise _review_error(
            "invalid_mime_type",
            "El tipo de archivo no es válido para esta precaptura.",
        )

    if extension == ".pdf":
        if content_type and content_type != "application/pdf":
            raise _review_error(
                "invalid_mime_type",
                "El tipo de archivo no coincide con un PDF válido.",
            )
        if not _sniff_pdf_bytes(payload):
            raise _review_error(
                "invalid_file_type",
                "El archivo debe ser JPG, PNG, WEBP o PDF.",
            )
        return extension

    if content_type and not content_type.startswith("image/"):
        raise _review_error(
            "invalid_mime_type",
            "El tipo de archivo no es válido para esta precaptura.",
        )
    return extension


def _validate_review_image_payload(payload: bytes) -> Tuple[int, int]:
    try:
        with Image.open(io.BytesIO(payload)) as img:
            img.verify()
        with Image.open(io.BytesIO(payload)) as img:
            width, height = img.size
    except Exception as exc:
        raise _review_error(
            "corrupt_image",
            "No pude leer la imagen. Sube una foto clara del documento.",
        ) from exc

    if width <= 0 or height <= 0:
        raise _review_error(
            "corrupt_image",
            "No pude leer la imagen. Sube una foto clara del documento.",
        )
    if width > MAX_REVIEW_IMAGE_DIMENSION or height > MAX_REVIEW_IMAGE_DIMENSION:
        raise _review_error(
            "image_too_large",
            "La imagen excede las dimensiones máximas permitidas.",
        )
    if width * height > MAX_REVIEW_IMAGE_PIXELS:
        raise _review_error(
            "image_too_large",
            "La imagen excede las dimensiones máximas permitidas.",
        )
    return width, height


def _render_pdf_review_assets(
    session_dir: Path,
    payload: bytes,
    *,
    start_page_index: int,
    remaining_slots: int,
) -> List[Dict[str, Any]]:
    if fitz is None:
        raise _review_error(
            "invalid_file_type",
            "Los PDF no están habilitados en este entorno de precaptura.",
        )
    try:
        document = fitz.open(stream=payload, filetype="pdf")
    except Exception as exc:
        raise _review_error(
            "corrupt_image",
            "No pude leer el PDF. Sube una versión clara del documento.",
        ) from exc

    with document:
        page_count = int(getattr(document, "page_count", 0) or 0)
        if page_count <= 0:
            raise _review_error(
                "corrupt_image",
                "No pude leer el PDF. Sube una versión clara del documento.",
            )
        if page_count > remaining_slots:
            raise _review_error(
                "too_many_files",
                f"Solo se permiten hasta {REVIEW_SESSION_MAX_FILES} páginas por revisión.",
            )

        stored_assets: List[Dict[str, Any]] = []
        for page_offset in range(page_count):
            page_index = start_page_index + page_offset
            page = document.load_page(page_offset)
            pix = page.get_pixmap(alpha=False)
            width, height = int(pix.width), int(pix.height)
            if width > MAX_REVIEW_IMAGE_DIMENSION or height > MAX_REVIEW_IMAGE_DIMENSION:
                raise _review_error(
                    "image_too_large",
                    "La imagen excede las dimensiones máximas permitidas.",
                )
            if width * height > MAX_REVIEW_IMAGE_PIXELS:
                raise _review_error(
                    "image_too_large",
                    "La imagen excede las dimensiones máximas permitidas.",
                )
            page_bytes = pix.tobytes("png")
            output_path = session_dir / f"page-{page_index:02d}.png"
            output_path.write_bytes(page_bytes)
            stored_assets.append(
                {
                    "page_index": page_index,
                    "image_path": str(output_path),
                    "sha256": hashlib.sha256(page_bytes).hexdigest(),
                    "width": width,
                    "height": height,
                }
            )
        return stored_assets


def _render_pdf_review_asset_pages(
    session_dir: Path, payload: bytes, *, pages: List[int]
) -> List[Dict[str, Any]]:
    """Render only the immutable one-based source pages admitted for a dossier."""
    if fitz is None:
        raise _review_error(
            "invalid_file_type", "Los PDF no están habilitados en este entorno."
        )
    try:
        document = fitz.open(stream=payload, filetype="pdf")
    except Exception as exc:
        raise _review_error(
            "corrupt_image", "No pude leer uno de los PDF del lote."
        ) from exc
    session_dir.mkdir(parents=True, exist_ok=True)
    with document:
        if not pages or pages != sorted(set(pages)) or pages[-1] > document.page_count:
            raise _review_error(
                "source_page_mismatch", "Las páginas no coinciden con el PDF."
            )
        stored_assets = []
        for page_index, source_page in enumerate(pages, 1):
            page = document.load_page(source_page - 1)
            pix = page.get_pixmap(alpha=False)
            width, height = int(pix.width), int(pix.height)
            if (
                width > MAX_REVIEW_IMAGE_DIMENSION
                or height > MAX_REVIEW_IMAGE_DIMENSION
                or width * height > MAX_REVIEW_IMAGE_PIXELS
            ):
                raise _review_error(
                    "image_too_large", "Una página del expediente excede el límite."
                )
            page_bytes = pix.tobytes("png")
            output_path = session_dir / f"page-{page_index:02d}.png"
            output_path.write_bytes(page_bytes)
            stored_assets.append(
                {
                    "page_index": page_index,
                    "source_pdf_page": source_page,
                    "image_path": str(output_path),
                    "sha256": hashlib.sha256(page_bytes).hexdigest(),
                    "width": width,
                    "height": height,
                }
            )
        return stored_assets


def _batch_player_page_map(document: Dict[str, Any]) -> Dict[str, int]:
    """Translate physical manifest pages to sequential stored-asset indices."""
    source_pages = document.get("pages") or []
    asset_index_by_source_page = {
        source_page: asset_index
        for asset_index, source_page in enumerate(source_pages, 1)
    }
    player_page_map: Dict[str, int] = {}
    players = (document.get("extraction") or {}).get("players") or []
    for player_slot, player in enumerate(players, 1):
        slot_ref = (
            str(player.get("slot_ref") or "") if isinstance(player, dict) else ""
        )
        parts = slot_ref.split(":", 2)
        try:
            source_page = int(parts[1])
        except (IndexError, ValueError) as exc:
            raise _review_error(
                "player_source_page_missing",
                "Un jugador no declara una página fuente válida.",
            ) from exc
        if parts[0] != "page" or source_page not in asset_index_by_source_page:
            raise _review_error(
                "player_source_page_mismatch",
                "La página fuente de un jugador no pertenece al expediente.",
            )
        player_page_map[str(player_slot)] = asset_index_by_source_page[source_page]
    return player_page_map


def _dedupe_review_items(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    deduped: List[Dict[str, Any]] = []
    for item in items:
        key = (
            str(item.get("code") or ""),
            str(item.get("field") or ""),
            str(item.get("message") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


















def _players_blocked_by_incident_policy(
    incident_policy: Optional[Dict[str, Any]],
) -> set:
    blocked = set()
    if not isinstance(incident_policy, dict):
        return blocked
    for player_result in incident_policy.get("player_results") or []:
        if not isinstance(player_result, dict):
            continue
        if player_result.get("eligibility_status") == "REJECTED" or not bool(
            player_result.get("counts_toward_minimum")
        ):
            blocked.add(int(player_result.get("player_index") or 0))
    blocked.discard(0)
    return blocked


def _build_review_commit_validation(
    extraction: Dict[str, Any],
    validation: Optional[Dict[str, Any]],
    *,
    review_session: Optional[RegistrationReviewSession] = None,
    incident_policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    enriched = dict(validation or {})
    incident_policy = incident_policy or _build_registration_incident_policy(extraction)
    blockers: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []

    team = extraction.get("team") or {}
    players = list(extraction.get("players") or [])
    team_name = (team.get("name") or "").strip()
    if not team_name or team_name.lower() == "unknown team":
        blockers.append(
            {
                "code": "NO_TEAM_NAME",
                "field": "team.name",
                "message": "No pude identificar un nombre usable para el equipo.",
            }
        )

    if extraction.get("staff"):
        blockers.append(_staff_governance_contract_blocker())

    for idx, player in enumerate(players):
        player_number = idx + 1
        field_prefix = f"players[{idx}]"
        if not _player_has_usable_signal(player):
            continue

        raw_curp = (player.get("curp") or "").strip().upper()
        curp, curp_truncated = _normalize_curp_for_storage(raw_curp)
        confidence = float(player.get("confidence") or 0.0)
        needs_review = bool(player.get("needs_review"))

        if raw_curp:
            if curp_truncated or len(curp or "") != 18:
                warnings.append(
                    {
                        "code": "CURP_TRUNCATED_OR_INVALID_SEVERE",
                        "field": f"{field_prefix}.curp",
                        "message": f"El CURP del jugador {player_number} está truncado o no es confiable.",
                    }
                )
        else:
            warnings.append(
                {
                    "code": "MISSING_OPTIONAL_CURP",
                    "field": f"{field_prefix}.curp",
                    "message": f"El jugador {player_number} no tiene CURP capturado.",
                }
            )

        if confidence < 0.7 or needs_review:
            warnings.append(
                {
                    "code": "LOW_CONFIDENCE_FIELD",
                    "field": field_prefix,
                    "message": f"El jugador {player_number} requiere revisión por baja confianza OCR.",
                }
            )

    manager = extraction.get("manager") or {}
    if not (manager.get("email") or "").strip():
        warnings.append(
            {
                "code": "MISSING_OPTIONAL_EMAIL",
                "field": "manager.email",
                "message": "El responsable no tiene email capturado.",
            }
        )
    if not (team.get("league") or "").strip():
        warnings.append(
            {
                "code": "UNCLEAR_LEAGUE",
                "field": "team.league",
                "message": "La liga no está clara en el draft actual.",
            }
        )
    if not (team.get("municipality") or "").strip():
        warnings.append(
            {
                "code": "UNCLEAR_MUNICIPALITY",
                "field": "team.municipality",
                "message": "El municipio no está claro en el draft actual.",
            }
        )

    if review_session is not None:
        if review_session.draft is None:
            blockers.append(
                {
                    "code": "DRAFT_MISSING",
                    "field": "draft",
                    "message": "La sesión no tiene draft activo para capturar.",
                }
            )
        if (
            str(review_session.status or "").strip().lower() == "committed"
            or review_session.committed_at is not None
            or review_session.committed_team_id is not None
        ):
            blockers.append(
                {
                    "code": "SESSION_ALREADY_COMMITTED",
                    "field": "session",
                    "message": "Esta sesión ya fue capturada previamente.",
                }
            )

    if incident_policy.get("team_decision") == "PENDING_MINIMUM_ROSTER":
        summary = incident_policy.get("summary") or {}
        blockers.append(
            {
                "code": "PENDING_MINIMUM_ROSTER",
                "field": "players",
                "message": (
                    f"El equipo tiene {int(summary.get('eligible_players') or 0)} "
                    "jugador(es) habilitados; se requieren "
                    f"{int(incident_policy.get('minimum_roster') or MINIMUM_ELIGIBLE_PLAYERS)}."
                ),
            }
        )

    blockers = _dedupe_review_items(blockers)
    warnings = _dedupe_review_items(warnings)
    enriched["incident_policy"] = incident_policy
    enriched["blockers"] = blockers
    enriched["warnings"] = warnings
    enriched["blocking_issue_count"] = len(blockers)
    enriched["warning_count"] = len(warnings)
    enriched["ready_to_commit"] = len(blockers) == 0
    enriched["capture_warning_count"] = len(warnings)
    enriched["capture_warning_messages"] = [item["message"] for item in warnings]
    return enriched


def _staff_governance_contract_blocker() -> Dict[str, str]:
    return {
        "code": "STAFF_GOVERNANCE_CONTRACT_REQUIRED",
        "field": "staff",
        "message": (
            "El cuerpo técnico está conservado en el draft, pero el contrato "
            "vigente de gobernanza solo autoriza jugadores."
        ),
    }


def _attach_batch_staff_governance_blocker(
    validation: Dict[str, Any],
) -> Dict[str, Any]:
    enriched = dict(validation or {})
    blockers = list(enriched.get("blockers") or [])
    blockers.append(_staff_governance_contract_blocker())
    blockers = _dedupe_review_items(blockers)
    enriched["blockers"] = blockers
    enriched["blocking_issue_count"] = len(blockers)
    enriched["ready_to_commit"] = False
    return enriched


def _batch_staff_evidence_preserved(
    current_extraction: Dict[str, Any], proposed_extraction: Dict[str, Any]
) -> bool:
    current_staff = current_extraction.get("staff")
    return (
        isinstance(current_staff, list)
        and len(current_staff) == 2
        and proposed_extraction.get("staff") == current_staff
    )


def _ensure_batch_reprocess_staff_preserved(
    *,
    batch_binding_exists: bool,
    current_extraction: Dict[str, Any],
    proposed_extraction: Dict[str, Any],
) -> None:
    if batch_binding_exists and not _batch_staff_evidence_preserved(
        current_extraction, proposed_extraction
    ):
        raise _review_error(
            "batch_staff_evidence_immutable",
            "El reproceso no puede eliminar ni cambiar el cuerpo técnico admitido.",
            status_code=409,
        )


def _ensure_batch_reprocess_supported(*, batch_binding_exists: bool) -> None:
    if batch_binding_exists:
        raise _review_error(
            "batch_reprocess_not_supported",
            "El reproceso OCR no está habilitado para expedientes admitidos por lote.",
            status_code=409,
        )


def _attach_unresolved_reprocess_blocker(
    validation: Dict[str, Any],
) -> Dict[str, Any]:
    """Block capture until REG-S05 resolves the current draft's REG-S03 decision."""
    enriched = dict(validation or {})
    blockers = list(enriched.get("blockers") or [])
    blockers.append(
        {
            "code": "UNRESOLVED_OCR_REPROCESS",
            "field": "draft.ocr_reprocess",
            "message": (
                "La lectura canónica contradice el draft vigente. "
                "Resuelve las diferencias mediante REG-S05 antes de capturar."
            ),
        }
    )
    blockers = _dedupe_review_items(blockers)
    enriched["blockers"] = blockers
    enriched["blocking_issue_count"] = len(blockers)
    enriched["ready_to_commit"] = False
    return enriched


def _wants_html_response(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return "text/html" in accept or "*/*" in accept


def _looks_like_asset_path(path: str) -> bool:
    clean = (path or "").strip().lower()
    if not clean:
        return False
    filename = clean.rsplit("/", 1)[-1]
    return "." in filename


def _render_not_found_page(request: Request) -> HTMLResponse:
    home_href = "/"
    attempted_path = escape(request.url.path or "/", quote=True)
    html = f"""
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Página no encontrada | sam.chat</title>
        <style>
            :root {{
                --ink: #0f172a;
                --muted: #5b6474;
                --line: rgba(148, 163, 184, 0.28);
                --bg-start: #07111f;
                --bg-end: #10324a;
                --card: rgba(255,255,255,0.96);
                --primary: #0f766e;
                --accent: #eab308;
            }}
            * {{ box-sizing: border-box; }}
            body {{
                margin: 0;
                min-height: 100vh;
                display: grid;
                place-items: center;
                font-family: "Segoe UI", "Helvetica Neue", sans-serif;
                color: var(--ink);
                background:
                    radial-gradient(circle at top left, rgba(234,179,8,0.18), transparent 28%),
                    radial-gradient(circle at bottom right, rgba(15,118,110,0.22), transparent 30%),
                    linear-gradient(140deg, var(--bg-start), var(--bg-end));
                padding: 24px;
            }}
            .card {{
                width: min(100%, 720px);
                background: var(--card);
                border: 1px solid var(--line);
                border-radius: 28px;
                padding: 32px;
                box-shadow: 0 24px 80px rgba(2, 8, 23, 0.35);
            }}
            .eyebrow {{
                display: inline-flex;
                gap: 8px;
                align-items: center;
                padding: 8px 12px;
                border-radius: 999px;
                background: rgba(15,118,110,0.1);
                color: var(--primary);
                font-size: 12px;
                font-weight: 700;
                letter-spacing: 0.08em;
                text-transform: uppercase;
            }}
            h1 {{
                margin: 18px 0 12px;
                font-size: clamp(2.4rem, 7vw, 4.5rem);
                line-height: 0.95;
                letter-spacing: -0.04em;
            }}
            p {{
                margin: 0;
                color: var(--muted);
                font-size: 1.02rem;
                line-height: 1.6;
            }}
            .path {{
                margin-top: 18px;
                padding: 14px 16px;
                border-radius: 16px;
                background: rgba(15, 23, 42, 0.04);
                border: 1px dashed rgba(148, 163, 184, 0.4);
                color: var(--ink);
                font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
                font-size: 0.95rem;
                word-break: break-word;
            }}
            .actions {{
                margin-top: 26px;
                display: flex;
                flex-wrap: wrap;
                gap: 12px;
            }}
            .btn {{
                text-decoration: none;
                border-radius: 14px;
                padding: 13px 18px;
                font-weight: 700;
                transition: transform 0.18s ease, box-shadow 0.18s ease, background 0.18s ease;
            }}
            .btn-primary {{
                background: linear-gradient(135deg, var(--accent), #f59e0b);
                color: #111827;
                box-shadow: 0 14px 28px rgba(245, 158, 11, 0.28);
            }}
            .btn-secondary {{
                background: rgba(15, 118, 110, 0.08);
                color: var(--primary);
                border: 1px solid rgba(15, 118, 110, 0.18);
            }}
            .btn:hover {{
                transform: translateY(-1px);
            }}
            .btn:focus-visible {{
                outline: 3px solid var(--primary);
                outline-offset: 3px;
            }}
            @media (prefers-reduced-motion: reduce) {{
                .btn {{
                    transition: none;
                }}
                .btn:hover {{
                    transform: none;
                }}
            }}
        </style>
    </head>
    <body>
        <main class="card">
            <div class="eyebrow">sam.chat · 404</div>
            <h1>Página no encontrada</h1>
            <p>La ruta que intentaste abrir no existe o ya no está disponible en esta instancia.</p>
            <div class="path">{attempted_path}</div>
            <div class="actions">
                <a class="btn btn-primary" href="{home_href}">Ir al inicio</a>
                <a class="btn btn-secondary" href="/assistant">Abrir assistant</a>
            </div>
        </main>
    </body>
    </html>
    """
    return HTMLResponse(content=html, status_code=404)


def _render_internal_error_page(request: Request, error_id: str) -> HTMLResponse:
    attempted_path = escape(request.url.path or "/", quote=True)
    safe_error_id = escape(error_id, quote=True)
    html = f"""
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Error temporal | sam.chat</title>
        <style>
            :root {{
                --ink: #0f172a;
                --muted: #5b6474;
                --line: rgba(148, 163, 184, 0.28);
                --bg-start: #07111f;
                --bg-end: #10324a;
                --card: rgba(255,255,255,0.96);
                --primary: #0f766e;
                --danger: #b45309;
            }}
            * {{ box-sizing: border-box; }}
            body {{
                margin: 0;
                min-height: 100vh;
                display: grid;
                place-items: center;
                font-family: "Segoe UI", "Helvetica Neue", sans-serif;
                color: var(--ink);
                background:
                    radial-gradient(circle at top left, rgba(180,83,9,0.18), transparent 28%),
                    radial-gradient(circle at bottom right, rgba(15,118,110,0.22), transparent 30%),
                    linear-gradient(140deg, var(--bg-start), var(--bg-end));
                padding: 24px;
            }}
            .card {{
                width: min(100%, 760px);
                background: var(--card);
                border: 1px solid var(--line);
                border-radius: 28px;
                padding: 32px;
                box-shadow: 0 24px 80px rgba(2, 8, 23, 0.35);
            }}
            .eyebrow {{
                display: inline-flex;
                gap: 8px;
                align-items: center;
                padding: 8px 12px;
                border-radius: 999px;
                background: rgba(180,83,9,0.1);
                color: var(--danger);
                font-size: 12px;
                font-weight: 800;
                letter-spacing: 0.08em;
                text-transform: uppercase;
            }}
            h1 {{
                margin: 18px 0 12px;
                font-size: clamp(2rem, 5vw, 3.4rem);
                line-height: 1;
                letter-spacing: -0.04em;
            }}
            p {{
                margin: 0 0 10px;
                color: var(--muted);
                font-size: 1.02rem;
                line-height: 1.6;
            }}
            .path, .request-id {{
                margin-top: 14px;
                padding: 12px 14px;
                border-radius: 16px;
                background: rgba(15, 23, 42, 0.04);
                border: 1px dashed rgba(148, 163, 184, 0.4);
                color: var(--ink);
                font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
                font-size: 0.92rem;
                word-break: break-word;
            }}
            .actions {{
                margin-top: 26px;
                display: flex;
                flex-wrap: wrap;
                gap: 12px;
            }}
            .btn {{
                text-decoration: none;
                border-radius: 14px;
                padding: 13px 18px;
                font-weight: 800;
            }}
            .btn-primary {{
                background: #0f766e;
                color: #fff;
            }}
            .btn-secondary {{
                background: rgba(15, 118, 110, 0.08);
                color: var(--primary);
                border: 1px solid rgba(15, 118, 110, 0.18);
            }}
            .btn:focus-visible {{
                outline: 3px solid var(--primary);
                outline-offset: 3px;
            }}
            @media (prefers-reduced-motion: reduce) {{
                .btn {{
                    transition: none;
                }}
            }}
        </style>
    </head>
    <body>
        <main class="card">
            <div class="eyebrow">sam.chat - error temporal</div>
            <h1>Esta pantalla no pudo cargar completa</h1>
            <p>El sistema ya registro el detalle tecnico. Puedes reintentar o volver al inicio sin perder la sesion.</p>
            <p>Si vuelve a pasar, comparte el identificador de error con soporte.</p>
            <div class="path">Ruta: {attempted_path}</div>
            <div class="request-id">Error ID: {safe_error_id}</div>
            <div class="actions">
                <a class="btn btn-primary" href="{attempted_path}">Reintentar</a>
                <a class="btn btn-secondary" href="/">Ir al inicio</a>
            </div>
        </main>
    </body>
    </html>
    """
    return HTMLResponse(content=html, status_code=500)


# FastAPI app
app = FastAPI(
    title="Copa Telmex Dashboard",
    description="View teams, players, and OCR registrations",
    version="1.0.0"
)


@app.exception_handler(404)
async def not_found_exception_handler(request: Request, exc: StarletteHTTPException):
    path = request.url.path or "/"
    if (
        request.method not in {"GET", "HEAD"}
        or path.startswith("/api/")
        or path.startswith("/ingress/")
        or _looks_like_asset_path(path)
        or not _wants_html_response(request)
    ):
        return JSONResponse(status_code=404, content={"detail": exc.detail or "Not Found"})
    return _render_not_found_page(request)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    path = request.url.path or "/"
    error_id = uuid4().hex[:12]
    logger.exception(
        "Unhandled request failure error_id=%s path=%s method=%s",
        error_id,
        path,
        request.method,
    )
    if (
        request.method not in {"GET", "HEAD"}
        or path.startswith("/api/")
        or path.startswith("/ingress/")
        or _looks_like_asset_path(path)
        or not _wants_html_response(request)
    ):
        return JSONResponse(
            status_code=500,
            content={
                "detail": "Unexpected server error",
                "error_id": error_id,
            },
        )
    return _render_internal_error_page(request, error_id)

MODERN_UI_HEAD_INJECTION = """
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style id="samchat-modern-theme">
  :root {
    --sam-ink: #0f172a;
    --sam-muted: #475569;
    --sam-line: #dbe2ea;
    --sam-primary: #0f766e;
    --sam-accent: #1d4ed8;
    --sam-bg-start: #0f172a;
    --sam-bg-end: #123a59;
    --sam-surface: #ffffff;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: "Segoe UI", "Helvetica Neue", sans-serif !important;
    color: var(--sam-ink);
    background:
      radial-gradient(circle at 20% 12%, rgba(255,255,255,0.10), transparent 35%),
      linear-gradient(140deg, var(--sam-bg-start), var(--sam-bg-end)) !important;
    min-height: 100vh;
  }
  .container {
    max-width: 1220px !important;
    margin: 20px auto !important;
    background: var(--sam-surface) !important;
    border-radius: 18px !important;
    border: 1px solid rgba(255,255,255,0.35) !important;
    box-shadow: 0 20px 60px rgba(5, 12, 24, 0.30) !important;
  }
  /* The login card keeps its own 380px layout; the global container
     width must not stretch it. Scoped to the login page only. */
  body.sam-login-page .container {
    max-width: 380px !important;
    margin: 0 auto !important;
    padding: 40px !important;
  }
  /* Operational data screens opt in from their local workspace shell. */
  body.sam-layout-data .container {
    width: 100% !important;
    max-width: none !important;
    margin: 0 !important;
  }
  h1, h2, h3 {
    color: var(--sam-ink) !important;
    letter-spacing: -0.01em;
  }
  p, small, label, td, li {
    color: var(--sam-muted);
  }
  nav {
    background: linear-gradient(110deg, #0b2539, #11354b) !important;
    border-radius: 16px 16px 0 0 !important;
    border: none !important;
  }
  .top-nav {
    margin: -24px -24px 18px;
    padding: 14px 20px;
    border-radius: 16px 16px 0 0;
    background: linear-gradient(110deg, #0b2539, #11354b);
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 16px;
    flex-wrap: wrap;
  }
  .top-nav-left, .top-nav-right {
    display: flex;
    align-items: center;
    gap: 12px;
    flex-wrap: wrap;
  }
  .brand-pill {
    color: #f8fafc !important;
    text-decoration: none;
    font-weight: 700;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    font-size: 0.75rem;
    border: 1px solid rgba(255,255,255,0.25);
    border-radius: 999px;
    padding: 8px 12px;
  }
  .top-links {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
  }
  .top-link {
    color: #dbeafe !important;
    text-decoration: none;
    padding: 8px 12px;
    border-radius: 10px;
    font-size: 0.95rem;
  }
  .top-link:hover {
    background: rgba(255,255,255,0.10);
    color: #ffffff !important;
  }
  .identity {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .identity-name {
    color: #f1f5f9 !important;
    font-size: 0.92rem;
  }
  .role-badge {
    color: #c7d2fe !important;
    background: rgba(79, 70, 229, 0.25);
    border: 1px solid rgba(199, 210, 254, 0.45);
    border-radius: 999px;
    padding: 3px 8px;
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 0.03em;
  }
  .logout-btn {
    text-decoration: none;
    background: #991b1b;
    color: #fff !important;
    padding: 8px 12px;
    border-radius: 10px;
    font-size: 0.9rem;
  }
  nav a {
    border-radius: 10px !important;
  }
  .btn, button, input[type="submit"], input[type="button"] {
    border-radius: 10px !important;
    border: 1px solid transparent;
    transition: background-color .18s ease, color .18s ease,
      border-color .18s ease, box-shadow .18s ease, transform .18s ease;
  }
  .btn:focus-visible, button:focus-visible,
  input[type="submit"]:focus-visible, input[type="button"]:focus-visible,
  a:focus-visible {
    outline: 3px solid var(--sam-accent);
    outline-offset: 2px;
  }
  @media (prefers-reduced-motion: reduce) {
    .btn, button, input[type="submit"], input[type="button"] {
      transition: none;
    }
    button:hover, .btn:hover,
    input[type="submit"]:hover, input[type="button"]:hover {
      transform: none;
    }
  }
  /* Improve WCAG contrast for legacy bright button colors used inline across routes */
  a[style*="background: #4CAF50"], a[style*="background-color: #4CAF50"],
  button[style*="background: #4CAF50"], button[style*="background-color: #4CAF50"],
  input[style*="background: #4CAF50"], input[style*="background-color: #4CAF50"],
  a[style*="background: #2196F3"], a[style*="background-color: #2196F3"],
  button[style*="background: #2196F3"], button[style*="background-color: #2196F3"],
  input[style*="background: #2196F3"], input[style*="background-color: #2196F3"],
  a[style*="background: #FF9800"], a[style*="background-color: #FF9800"],
  button[style*="background: #FF9800"], button[style*="background-color: #FF9800"],
  input[style*="background: #FF9800"], input[style*="background-color: #FF9800"] {
    color: #0f172a !important;
    font-weight: 700;
  }
  button:hover, .btn:hover, input[type="submit"]:hover, input[type="button"]:hover {
    transform: translateY(-1px);
  }
  table {
    border-collapse: separate !important;
    border-spacing: 0 !important;
    border: 1px solid var(--sam-line) !important;
    border-radius: 12px !important;
    overflow: hidden !important;
    background: #fff !important;
  }
  th {
    background: linear-gradient(90deg, #0f766e, #0e7490) !important;
    color: #f8fafc !important;
    border-bottom: 1px solid rgba(255,255,255,0.12) !important;
  }
  td {
    border-bottom: 1px solid #edf2f7 !important;
  }
  tr:hover td {
    background: #f8fafc;
  }
  input[type="text"], input[type="email"], input[type="password"], input[type="number"], input[type="date"], select, textarea {
    border: 1px solid #cbd5e1 !important;
    border-radius: 10px !important;
    padding: 10px 12px !important;
    background: #fff;
  }
  input:focus, select:focus, textarea:focus {
    outline: none;
    border-color: var(--sam-accent) !important;
    box-shadow: 0 0 0 3px rgba(29,78,216,0.14);
  }
  /* 1) Form UX polish */
  form {
    display: block;
  }
  .form-group {
    margin-bottom: 18px !important;
  }
  .form-group label {
    color: var(--sam-ink) !important;
    font-weight: 600 !important;
    margin-bottom: 6px !important;
  }
  .form-group small {
    color: #64748b !important;
    font-size: 12px !important;
    line-height: 1.4;
  }
  details {
    border: 1px solid var(--sam-line);
    border-radius: 10px;
  }
  details > summary {
    color: var(--sam-ink) !important;
  }

  /* 2) Unified alert feedback blocks */
  .sam-alert {
    border-radius: 10px !important;
    padding: 12px 14px !important;
    margin-bottom: 16px !important;
    border-left-width: 5px !important;
    border-left-style: solid !important;
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
  }
  .sam-alert-error {
    background: #fef2f2 !important;
    color: #991b1b !important;
    border: 1px solid #fecaca !important;
    border-left-color: #dc2626 !important;
  }
  .sam-alert-success {
    background: #f0fdf4 !important;
    color: #14532d !important;
    border: 1px solid #bbf7d0 !important;
    border-left-color: #16a34a !important;
  }
  .sam-alert-warning {
    background: #fffbeb !important;
    color: #92400e !important;
    border: 1px solid #fde68a !important;
    border-left-color: #d97706 !important;
  }

  /* Shared information tables keep headings and horizontal access visible. */
  .sam-information-table {
    overflow:auto !important;
    max-block-size:min(68vh, 46rem) !important;
    scrollbar-gutter:stable;
    -webkit-overflow-scrolling:touch;
  }
  .sam-information-table > table { overflow:visible !important; }
  .sam-information-table > table > thead > tr > th {
    position:sticky !important;
    top:0;
    z-index:3;
    background:#0f172a;
    color:#f8fafc;
  }
  .sam-table-scrollbar {
    position:fixed;
    z-index:30;
    overflow-x:auto;
    overflow-y:hidden;
    height:20px;
    background:#fff;
    border:1px solid var(--sam-line);
  }
  .sam-table-scrollbar[hidden] { display:none; }
  .sam-table-scrollbar > div { height:1px; }

  .sam-table-wrap {
    width: 100%;
    border-radius: 12px;
    border: 1px solid var(--sam-line);
    background: #fff;
  }
  .sam-table-wrap table {
    width: 100%;
    margin: 0 !important;
    border: none !important;
    border-radius: 0 !important;
  }
  @media (max-width: 960px) {
    .sam-table-wrap {
      overflow-x: auto;
      overflow-y: visible;
      -webkit-overflow-scrolling: touch;
    }
    .sam-table-wrap table { min-width: 920px; }
  }
  @media (max-width: 768px) {
    body { padding: 10px !important; }
    .container { margin: 8px auto !important; border-radius: 14px !important; padding: 14px !important; }
    .top-nav { margin: -14px -14px 14px; padding: 12px; border-radius: 14px 14px 0 0; }
    table { font-size: 13px; white-space: nowrap; }
    .btn, button:not(.password-toggle),
    input[type="submit"], input[type="button"] {
      width: 100%;
      margin-top: 6px;
    }
    body.sam-login-page .container {
      padding: 24px !important;
    }
    body.sam-login-page .password-toggle {
      width: 44px;
      margin-top: 0;
    }
    .actions {
      display: grid !important;
      grid-template-columns: 1fr !important;
      gap: 8px !important;
    }
  }
</style>
<script>
  document.addEventListener('DOMContentLoaded', function() {
    const informationTables = new Map();
    const initializeTable = function(table) {
      if (informationTables.has(table)) return;
      let wrapper = table.parentElement;
      if (!wrapper.matches('.table-shell, .ar-table-wrap, .table-wrap, .sam-table-wrap')) {
        wrapper = document.createElement('div');
        wrapper.className = 'sam-table-wrap';
        table.parentNode.insertBefore(wrapper, table);
        wrapper.appendChild(table);
      }
      // Detail key/value tables retain their existing compact layout.
      if (!table.tHead) return;
      wrapper.classList.add('sam-information-table');
      wrapper.tabIndex = 0;
      wrapper.setAttribute('role', 'region');
      const title = table.getAttribute('aria-label') ||
        table.caption?.textContent.trim() || 'Tabla de información';
      wrapper.setAttribute('aria-label', title);
      const bar = document.createElement('div');
      bar.className = 'sam-table-scrollbar';
      bar.tabIndex = 0;
      bar.setAttribute('role', 'region');
      bar.setAttribute('aria-label', 'Desplazamiento horizontal: ' + title);
      const track = document.createElement('div');
      bar.appendChild(track);
      document.body.appendChild(bar);
      const update = function() {
        const rect = wrapper.getBoundingClientRect();
        const width = Math.min(rect.right, window.innerWidth) - Math.max(rect.left, 0);
        const visible = rect.bottom > 20 && rect.top < window.innerHeight - 20;
        bar.hidden = !visible || width <= 0 || wrapper.scrollWidth <= wrapper.clientWidth + 1;
        if (bar.hidden) return;
        bar.style.left = Math.max(rect.left, 0) + 'px';
        bar.style.width = width + 'px';
        bar.style.bottom = Math.max(0, window.innerHeight - rect.bottom) + 'px';
        track.style.width = (wrapper.scrollWidth - wrapper.clientWidth + bar.clientWidth) + 'px';
        bar.scrollLeft = wrapper.scrollLeft;
      };
      wrapper.addEventListener('scroll', function() { bar.scrollLeft = wrapper.scrollLeft; });
      bar.addEventListener('scroll', function() { wrapper.scrollLeft = bar.scrollLeft; });
      window.addEventListener('scroll', update, {passive:true});
      window.addEventListener('resize', update, {passive:true});
      const resizeObserver = new ResizeObserver(update);
      resizeObserver.observe(table);
      resizeObserver.observe(wrapper);
      informationTables.set(table, function() {
        resizeObserver.disconnect();
        window.removeEventListener('scroll', update);
        window.removeEventListener('resize', update);
        bar.remove();
      });
      update();
    };
    const refreshTables = function() {
      informationTables.forEach(function(dispose, table) {
        if (!table.isConnected) {
          dispose();
          informationTables.delete(table);
        }
      });
      document.querySelectorAll('table').forEach(initializeTable);
      // Row replacement can change width before the next ResizeObserver event.
      window.dispatchEvent(new Event('resize'));
    };
    let refreshPending = false;
    new MutationObserver(function() {
      if (refreshPending) return;
      refreshPending = true;
      requestAnimationFrame(function() {
        refreshPending = false;
        refreshTables();
      });
    }).observe(document.body, {childList:true, subtree:true});
    refreshTables();

    document.querySelectorAll('div[style*=\"#f8d7da\"], div[style*=\"#721c24\"], div[style*=\"#dc3545\"]').forEach(function(el) {
      el.classList.add('sam-alert', 'sam-alert-error');
    });
    document.querySelectorAll('div[style*=\"#d4edda\"], div[style*=\"#155724\"], div[style*=\"#28a745\"]').forEach(function(el) {
      el.classList.add('sam-alert', 'sam-alert-success');
    });
    document.querySelectorAll('div[style*=\"#fff3cd\"], div[style*=\"#856404\"], div[style*=\"#ffc107\"]').forEach(function(el) {
      el.classList.add('sam-alert', 'sam-alert-warning');
    });
  });
</script>
"""

# Add session middleware for authentication
session_secret_key = _require_session_secret_key()
session_https_only = (os.getenv("APP_URL") or "https://sam.chat").lower().startswith("https://")
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret_key,
    session_cookie="samchat_session",
    max_age=86400,  # 24 hours
    same_site="lax",
    https_only=session_https_only,
)


def _inject_modern_theme(html: str) -> str:
    if "samchat-modern-theme" in html:
        return html
    if "</head>" in html:
        return html.replace("</head>", f"{MODERN_UI_HEAD_INJECTION}</head>", 1)
    return html


@app.middleware("http")
async def modernize_html_middleware(request: Request, call_next):
    response = await call_next(request)
    content_type = (response.headers.get("content-type") or "").lower()

    # Keep static SPA bundles untouched.
    if isinstance(response, FileResponse) or "text/html" not in content_type:
        return response

    body = b""
    async for chunk in response.body_iterator:
        body += chunk

    try:
        html = body.decode("utf-8")
    except UnicodeDecodeError:
        return _rebuild_buffered_response(response, body)

    themed_html = _inject_modern_theme(html)
    if themed_html == html:
        return _rebuild_buffered_response(response, body)

    return _rebuild_buffered_response(response, themed_html.encode("utf-8"), body_changed=True)


def _rebuild_buffered_response(response, body: bytes, *, body_changed: bool = False) -> Response:
    """Rebuild a drained response without collapsing repeated raw headers."""
    rebuilt = Response(
        content=body,
        status_code=response.status_code,
        background=response.background,
    )
    raw_headers = list(response.raw_headers)
    if body_changed:
        raw_headers = [
            (name, value)
            for name, value in raw_headers
            if name.lower() != b"content-length"
        ]
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))
    rebuilt.raw_headers = raw_headers
    return rebuilt

allowed_origins = _build_allowed_origins()

# Add CORS middleware to allow requests from the public app domain.
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Accept", "Authorization", "Content-Type", "X-Requested-With"],
)


def _raise_dashboard_internal_error(action: str) -> None:
    """Return a stable error without exposing SQL values or constraint details."""
    current_error = sys.exc_info()[1]
    if isinstance(current_error, DBAPIError):
        logger.error("%s: database operation failed", action)
    else:
        logger.exception("%s: unexpected failure", action)
    raise HTTPException(
        status_code=500,
        detail="No se pudo completar la operación. Intenta nuevamente.",
    ) from None

# Mount static files directory for photos
photos_dir = Path(__file__).parent / "photos"
photos_dir.mkdir(parents=True, exist_ok=True)
PUBLIC_PHOTO_TOP_LEVEL_DIRS = frozenset({"public"})


def _normalized_photo_asset_path(asset_path: str) -> str:
    return unquote(str(asset_path or "")).replace("\\", "/").lstrip("/")


def _resolve_photo_asset_path(asset_path: str) -> Path:
    normalized = _normalized_photo_asset_path(asset_path)
    if not normalized:
        raise HTTPException(status_code=404, detail="Photo not found")

    root = photos_dir.resolve()
    candidate = (root / normalized).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=404, detail="Photo not found")

    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Photo not found")
    return candidate


def _is_requested_public_photo_asset(asset_path: str) -> bool:
    parts = [part for part in _normalized_photo_asset_path(asset_path).split("/") if part]
    return bool(parts) and parts[0] in PUBLIC_PHOTO_TOP_LEVEL_DIRS


def _is_canonical_review_photo_asset(asset_path: str) -> bool:
    parts = [part for part in _normalized_photo_asset_path(asset_path).split("/") if part]
    return (
        len(parts) >= 4
        and parts[0] == "review_sessions"
        and parts[2] == "canonical_shadow"
    )


def _is_public_photo_asset_path(asset_path: Path) -> bool:
    for public_dir_name in PUBLIC_PHOTO_TOP_LEVEL_DIRS:
        public_root = (photos_dir / public_dir_name).resolve()
        try:
            asset_path.relative_to(public_root)
            return True
        except ValueError:
            continue
    return False


@app.get("/photos/{path:path}", include_in_schema=False)
async def serve_photo_asset(path: str, request: Request):
    requested_public_asset = _is_requested_public_photo_asset(path)
    canonical_review_asset = _is_canonical_review_photo_asset(path)
    asset_path = _resolve_photo_asset_path(path)
    public_asset = _is_public_photo_asset_path(asset_path)
    if requested_public_asset and not public_asset:
        raise HTTPException(status_code=404, detail="Photo not found")
    if canonical_review_asset:
        _ensure_registration_review_access(request)
    elif not public_asset:
        _ensure_legacy_copa_dashboard_access(request)
        parts = asset_path.relative_to(photos_dir.resolve()).parts
        if len(parts) >= 3 and parts[0] == "players":
            try:
                team_id = UUID(parts[1])
            except ValueError:
                team_id = None
            if team_id is not None:
                async with async_session_maker() as session:
                    team = await session.get(Team, team_id)
                    if team is None or not await _visible_ctt_roster_teams(
                        session, request, [team]
                    ):
                        raise HTTPException(status_code=404, detail="Photo not found")
    headers = None if public_asset else {"Cache-Control": "private, no-store"}
    return FileResponse(str(asset_path), headers=headers)


@app.get("/api/registration-photos/{photo_sha256}", include_in_schema=False)
async def serve_committed_registration_photo(photo_sha256: str, request: Request):
    """A staged private photo is visible only through a committed v2 reference."""
    _ensure_legacy_copa_dashboard_access(request)
    if re.fullmatch(r"[0-9a-f]{64}", photo_sha256) is None:
        raise HTTPException(status_code=404, detail="Photo unavailable")
    try:
        from devnous.copa_telmex.staff_photo_store import PrivateReviewPhotoStore

        configured_root = os.environ.get("CTT_REVIEW_PHOTO_ROOT")
        if not configured_root:
            raise ValueError("photo storage unavailable")
        root = Path(configured_root)
        if not root.is_absolute() or root.resolve().is_relative_to(
            photos_dir.resolve()
        ):
            raise ValueError("private photos must remain outside the web root")
        async with async_session_maker() as session:
            committed = (
                await session.execute(
                    text("SELECT public.ctt_photo_is_committed(:photo_sha256)"),
                    {"photo_sha256": photo_sha256},
                )
            ).scalar_one()
            if committed is not True:
                raise ValueError("photo is not committed")
            path = f"ctt-photo:{photo_sha256}"
            player_photo = select(Player.id).where(
                Player.team_id == Team.id,
                Player.photo_path == path,
                Player.governance_state == "ACTIVE",
                Player.finality_receipt_id.is_not(None),
            )
            staff_photo = select(TeamStaff.id).where(
                TeamStaff.team_id == Team.id,
                TeamStaff.photo_path == path,
                TeamStaff.governance_state == "ACTIVE",
                TeamStaff.finality_receipt_id.is_not(None),
            )
            owners = list(
                await session.scalars(
                    select(Team).where(player_photo.exists() | staff_photo.exists())
                )
            )
            if not await _visible_ctt_roster_teams(session, request, owners):
                raise ValueError("photo outside the registration scope")
        raw = PrivateReviewPhotoStore(root).read(photo_sha256 + ".jpg")
        return Response(
            raw,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    except Exception:
        raise HTTPException(status_code=404, detail="Photo unavailable") from None


# Mount static files directory for general static files (manuals, etc.)
static_dir = Path(__file__).parent / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# Include expense management routes
app.include_router(auth_router)  # Auth routes (login/logout) - no prefix
app.include_router(admin_router)
if operations_analytics_router is not None:
    app.include_router(operations_analytics_router)
app.include_router(webhook_router, prefix="/ingress")
app.include_router(user_router)
app.include_router(client_executive_router)
app.include_router(client_reporting_router)
app.include_router(support_router)
app.include_router(assistant_router)
# Some deployments/proxies only expose the app under `/copa-america/*`.
# Mount assistant API there too so the SPA can reach it reliably.
app.include_router(assistant_router, prefix="/copa-america", include_in_schema=False)


@app.get("/.well-known/change-password", include_in_schema=False)
async def password_change_discovery() -> RedirectResponse:
    """Send password managers to SamChat's authenticated password-change flow."""
    return RedirectResponse(
        url="/login?next=/panel/cambiar-contrasena",
        status_code=302,
    )


# Database setup: use DATABASE_URL in production (e.g. sam.chat) so the same DB backs /admin/gastos
_db_url = _require_database_url_for_runtime()
if _db_url.startswith("postgresql://") and "+asyncpg" not in _db_url:
    _db_url = _db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
db_url = _db_url
db_engine = create_async_engine(
    db_url,
    pool_size=5,
    max_overflow=10,
    pool_pre_ping=True
)
async_session_maker = async_sessionmaker(
    db_engine,
    class_=AsyncSession,
    expire_on_commit=False
)

# Set session maker for expense admin, webhook, user, auth routes, and dependencies
set_admin_session_maker(async_session_maker)
set_webhook_session_maker(async_session_maker)
set_sat_background_session_maker(async_session_maker)
set_user_session_maker(async_session_maker)
set_auth_session_maker(async_session_maker)
set_dependencies_session_maker(async_session_maker)

# Templates directory
templates_dir = Path(__file__).parent / "templates"
templates_dir.mkdir(exist_ok=True)
templates = Jinja2Templates(directory=str(templates_dir))
app.include_router(create_ctt_report_router(templates))

public_app_url = (os.getenv("APP_URL") or "https://sam.chat").rstrip("/")
copa_america_frontend_url = os.getenv("COPA_AMERICA_FRONTEND_URL", f"{public_app_url}/copa-america/")
copa_telmex_frontend_url = os.getenv("COPA_TELMEX_FRONTEND_URL", f"{public_app_url}/telmex/")

review_uploads_dir = photos_dir / "review_sessions"
review_uploads_dir.mkdir(parents=True, exist_ok=True)
ctt_layout_path = Path(__file__).parent / "config" / "layout_ctt_2026.json"


def _reprocess_prompt_config_hash() -> str:
    layout_hash = (
        "sha256:" + hashlib.sha256(ctt_layout_path.read_bytes()).hexdigest()
        if ctt_layout_path.is_file()
        else None
    )
    return sha256_binding(
        {
            "review_ocr_provider": review_ocr_provider,
            "layout_hash": layout_hash,
            "pipeline_contract": "samchat-registration-reprocess-v1",
            "normalization_policy": "samchat-registration-field-normalization-v1",
        }
    )
_ctt_layout_cache: Optional[Dict[str, Any]] = None


def _load_ctt_layout() -> Optional[Dict[str, Any]]:
    global _ctt_layout_cache
    if _ctt_layout_cache is not None:
        return _ctt_layout_cache
    if not ctt_layout_path.exists():
        return None
    try:
        _ctt_layout_cache = json.loads(ctt_layout_path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("Could not load CTT layout from %s", ctt_layout_path, exc_info=True)
        _ctt_layout_cache = None
    return _ctt_layout_cache


def _review_pii_path_inventory() -> List[Dict[str, Any]]:
    return build_review_pii_path_inventory(
        photos_root=photos_dir,
        review_uploads_dir=review_uploads_dir,
    )


def _build_review_retention_session_summaries(
    sessions: Optional[Iterable[RegistrationReviewSession]],
) -> List[Dict[str, Any]]:
    summaries: List[Dict[str, Any]] = []
    for review_session in list(sessions or []):
        draft = getattr(review_session, "draft", None)
        updated_at = getattr(review_session, "updated_at", None) or getattr(review_session, "started_at", None)
        summaries.append(
            {
                "session_id": str(getattr(review_session, "id", "") or ""),
                "status": str(getattr(review_session, "status", "") or ""),
                "started_at": getattr(review_session, "started_at", None),
                "updated_at": updated_at,
                "has_assets": bool(list(getattr(review_session, "assets", []) or [])),
                "has_draft": draft is not None,
            }
        )
    return summaries


def _plan_registration_review_retention(
    *,
    sessions: Optional[Iterable[RegistrationReviewSession]] = None,
    now: Optional[datetime] = None,
    dry_run: Optional[bool] = None,
) -> Dict[str, Any]:
    return plan_review_data_retention(
        photos_root=photos_dir,
        review_uploads_dir=review_uploads_dir,
        session_summaries=_build_review_retention_session_summaries(sessions),
        now=now,
        dry_run=REVIEW_PURGE_DRY_RUN if dry_run is None else dry_run,
        apply_changes=False,
    )


review_ocr_runner = LocalOCRRunner(
    repo_root=Path(__file__).parent,
    timeout_seconds=max(10.0, float(os.getenv("LOCAL_OCR_TIMEOUT_SECONDS", "180"))),
)
review_ocr_provider = (os.getenv("REVIEW_OCR_PROVIDER") or "").strip().lower()
review_anthropic_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
review_openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
if not review_ocr_provider:
    if review_anthropic_key:
        review_ocr_provider = "anthropic"
    elif review_openai_key:
        review_ocr_provider = "openai"
    else:
        review_ocr_provider = "local"

review_ocr_agent: Optional[OCRAgent] = None
if review_anthropic_key:
    try:
        review_ocr_agent = OCRAgent(anthropic_api_key=review_anthropic_key)
    except Exception:
        logger.warning("Could not initialize review OCRAgent; local fallback only", exc_info=True)


def _minimal_review_extraction(note: Optional[str] = None) -> Dict[str, Any]:
    return {
        "team": {
            "name": "",
            "category": None,
            "gender": None,
            "league": None,
            "municipality": None,
            "state": None,
            "confidence": 0.0,
        },
        "responsables": [],
        "manager": {
            "name": "",
            "role": "delegado",
            "phone": None,
            "email": None,
            "confidence": 0.0,
        },
        "players": [],
        "is_front": True,
        "overall_confidence": 0.0,
        "form_type": "roster",
        "notes": note,
    }


def _normalize_review_extraction(payload: Optional[Dict[str, Any]], note: Optional[str] = None) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return _minimal_review_extraction(note=note)
    try:
        normalized = RegistrationFormExtraction.model_validate(payload).model_dump(mode="json")
    except Exception as exc:
        fallback_note = note or f"No pude normalizar la extracción OCR: {exc}"
        return _minimal_review_extraction(note=fallback_note)
    if note:
        merged_note = " | ".join(part for part in [normalized.get("notes"), note] if part)
        normalized["notes"] = merged_note
    if isinstance(payload.get("staff"), list):
        normalized["staff"] = copy.deepcopy(payload["staff"])
    return normalized


def _review_extraction_has_signal(extraction: Dict[str, Any]) -> bool:
    team_name = ((extraction.get("team") or {}).get("name") or "").strip()
    if team_name and team_name.lower() != "unknown team":
        return True
    return bool(extraction.get("players"))


def _backend_unavailable_issues(raw_payload: Optional[Dict[str, Any]]) -> List[str]:
    raw = raw_payload if isinstance(raw_payload, dict) else {}
    backend = raw.get("backend") if isinstance(raw.get("backend"), dict) else {}
    issues: List[str] = []

    for key, label in (
        ("qianfan", "Qianfan"),
        ("moondream", "Moondream"),
        ("trocr", "TrOCR"),
    ):
        status = backend.get(key)
        if not isinstance(status, dict):
            continue
        if not status.get("configured", True) or status.get("available"):
            continue
        detail = str(status.get("error") or "modelo no disponible").strip()
        issues.append(f"{label}: {detail}")
    return issues


def _backend_failure_note(raw_payload: Optional[Dict[str, Any]]) -> Optional[str]:
    issues = _backend_unavailable_issues(raw_payload)
    if not issues:
        return None
    return "OCR local no disponible todavía. El servidor no pudo cargar sus modelos: " + " | ".join(issues)


def _current_review_asset_path(image_path: str) -> Path:
    """Use a copied immutable review asset from the active release if present."""
    path = Path(image_path)
    release = photos_dir.parent
    if not path.is_absolute() or not release.name.startswith("gastos-prod-"):
        return path
    try:
        parts = path.resolve().relative_to(release.parent.resolve()).parts
        if (
            len(parts) < 5
            or not parts[0].startswith("gastos-prod-")
            or parts[1:3] != ("photos", "review_sessions")
        ):
            return path
        UUID(parts[3])
        root = photos_dir.resolve()
        candidate = root.joinpath(*parts[2:]).resolve()
        candidate.relative_to(root)
        return candidate if candidate.is_file() else path
    except (OSError, ValueError):
        return path


def _review_public_path(image_path: str) -> str:
    path = _current_review_asset_path(image_path)
    try:
        relative = path.relative_to(photos_dir.resolve())
        return f"/photos/{relative.as_posix()}"
    except ValueError:
        return image_path


def _review_asset_public_url(asset: RegistrationReviewAsset) -> Optional[str]:
    if re.fullmatch(r"ctt-cas-v2:[0-9a-f]{64}", asset.image_path or ""):
        return (
            f"/api/registration-review-batches/sessions/{asset.session_id}"
            f"/assets/{asset.id}"
        )
    original = Path(asset.image_path)
    active = _current_review_asset_path(asset.image_path)
    if active != original:
        try:
            if hashlib.sha256(active.read_bytes()).hexdigest() != asset.sha256:
                return None
        except OSError:
            return None
    return _review_public_path(asset.image_path)


def _storage_relative_path(image_path: str) -> str:
    path = Path(image_path)
    try:
        return path.relative_to(Path(__file__).parent).as_posix()
    except ValueError:
        return image_path


def _public_storage_path(image_path: Optional[str]) -> Optional[str]:
    clean = str(image_path or "").strip().replace("\\", "/")
    if not clean:
        return None
    if re.fullmatch(r"ctt-photo:[0-9a-f]{64}", clean):
        return "/api/registration-photos/" + clean[len("ctt-photo:") :]
    if clean.startswith("/photos/"):
        return clean
    if clean.startswith("/"):
        return clean
    return f"/{clean}"


def _session_asset_payload(asset: RegistrationReviewAsset) -> Dict[str, Any]:
    return {
        "id": str(asset.id),
        "page_index": asset.page_index,
        "image_path": asset.image_path,
        "image_url": _review_asset_public_url(asset),
        "width": asset.width,
        "height": asset.height,
        "sha256": asset.sha256,
    }


def _get_review_extraction(draft: Optional[RegistrationReviewDraft]) -> Dict[str, Any]:
    if not draft:
        return _minimal_review_extraction()
    review_edits = draft.review_edits if isinstance(draft.review_edits, dict) else None
    extraction = draft.extraction if isinstance(draft.extraction, dict) else None
    return _normalize_review_extraction(review_edits or extraction)


def _build_review_validation(
    extraction: Dict[str, Any],
    raw_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    team = extraction.get("team") or {}
    players = extraction.get("players") or []
    issues: List[Dict[str, str]] = []
    player_rows: List[Dict[str, Any]] = []

    for backend_issue in _backend_unavailable_issues(raw_payload):
        issues.append({"level": "error", "message": backend_issue})

    team_name = (team.get("name") or "").strip()
    if not team_name or team_name.lower() == "unknown team":
        issues.append({"level": "error", "message": "Falta confirmar el nombre del equipo."})

    if not players:
        issues.append({"level": "error", "message": "No se detectaron jugadores en la cédula."})

    low_confidence_rows = 0
    review_rows = 0
    long_curp_rows = 0
    ambiguous_birth_year_rows = 0
    invalid_birth_date_rows = 0
    for idx, player in enumerate(players, 1):
        row_issues: List[str] = []
        confidence = float(player.get("confidence") or 0.0)
        name = (player.get("name") or "").strip()
        raw_curp = (player.get("curp") or "").strip().upper()
        curp, curp_truncated = _normalize_curp_for_storage(raw_curp)
        birth_date = (player.get("birth_date") or "").strip()
        needs_review = bool(player.get("needs_review"))

        if not name:
            row_issues.append("Nombre vacío")
        if not birth_date:
            row_issues.append("Falta fecha")
        else:
            if _birth_date_has_two_digit_year(birth_date):
                row_issues.append("Fecha con año de 2 dígitos")
                ambiguous_birth_year_rows += 1
            elif _parse_birth_date(birth_date) is None:
                row_issues.append("Fecha no reconocida")
                invalid_birth_date_rows += 1
        if not raw_curp:
            row_issues.append("Falta CURP")
        elif curp_truncated:
            row_issues.append("CURP mayor a 18; se truncará al capturar")
            long_curp_rows += 1
        elif len(curp or "") != 18:
            row_issues.append("CURP incompleto")
        if confidence < 0.7:
            row_issues.append("Confianza baja")
            low_confidence_rows += 1
        if needs_review:
            row_issues.append("Marcado para revisión")
            review_rows += 1

        player_rows.append(
            {
                "index": idx,
                "confidence": confidence,
                "needs_review": needs_review,
                "issues": row_issues,
                "warning_count": len(row_issues),
            }
        )

    if low_confidence_rows:
        issues.append(
            {
                "level": "warning",
                "message": f"{low_confidence_rows} jugador(es) con confianza OCR menor a 0.70.",
            }
        )
    if review_rows:
        issues.append(
            {
                "level": "warning",
                "message": f"{review_rows} jugador(es) marcados para revisión manual.",
            }
        )
    if long_curp_rows:
        issues.append(
            {
                "level": "warning",
                "message": f"{long_curp_rows} CURP(s) superan 18 caracteres y se truncarán al capturar.",
            }
        )
    if ambiguous_birth_year_rows:
        issues.append(
            {
                "level": "warning",
                "message": f"{ambiguous_birth_year_rows} fecha(s) usan año de 2 dígitos. Conviene confirmarlas antes de capturar.",
            }
        )
    if invalid_birth_date_rows:
        issues.append(
            {
                "level": "warning",
                "message": f"{invalid_birth_date_rows} fecha(s) no tienen un formato reconocible. Se guardarán sin fecha si no se corrigen.",
            }
        )

    capture_warning_messages: List[str] = []
    for issue in issues:
        message = str(issue.get("message") or "").strip()
        if "se truncarán al capturar" in message or "año de 2 dígitos" in message or "Se guardarán sin fecha" in message:
            capture_warning_messages.append(message)

    return {
        "needs_review": any(item["level"] == "error" for item in issues) or review_rows > 0,
        "needs_human_review": any(item["level"] == "error" for item in issues) or review_rows > 0,
        "issue_count": len(issues),
        "player_count": len(players),
        "review_player_count": review_rows,
        "low_confidence_player_count": low_confidence_rows,
        "long_curp_player_count": long_curp_rows,
        "ambiguous_birth_year_player_count": ambiguous_birth_year_rows,
        "invalid_birth_date_player_count": invalid_birth_date_rows,
        "capture_warning_count": len(capture_warning_messages),
        "capture_warning_messages": capture_warning_messages,
        "issues": issues,
        "player_rows": player_rows,
    }


def _merge_team_payload(primary: Dict[str, Any], candidate: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(primary or {})
    for key in ("name", "category", "gender", "league", "municipality", "state"):
        current = (merged.get(key) or "").strip() if isinstance(merged.get(key), str) else merged.get(key)
        incoming = (candidate.get(key) or "").strip() if isinstance(candidate.get(key), str) else candidate.get(key)
        if key == "name" and current and str(current).lower() == "unknown team":
            current = None
        if not current and incoming:
            merged[key] = incoming
    merged["confidence"] = max(float(primary.get("confidence") or 0.0), float(candidate.get("confidence") or 0.0))
    return merged


def _merge_manager_payload(primary: Optional[Dict[str, Any]], candidate: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not primary and not candidate:
        return None
    merged = dict(primary or {})
    for key in ("name", "role", "phone", "email"):
        current = (merged.get(key) or "").strip() if isinstance(merged.get(key), str) else merged.get(key)
        incoming = (candidate or {}).get(key)
        if isinstance(incoming, str):
            incoming = incoming.strip()
        if not current and incoming:
            merged[key] = incoming
    merged["confidence"] = max(float((primary or {}).get("confidence") or 0.0), float((candidate or {}).get("confidence") or 0.0))
    return merged if any(merged.get(k) for k in ("name", "phone", "email")) else None


def _player_identity_key(player: Dict[str, Any]) -> Tuple[str, str]:
    curp = (player.get("curp") or "").strip().upper()
    if curp:
        return ("curp", curp)
    name = " ".join((player.get("name") or "").upper().split())
    birth_date = (player.get("birth_date") or "").strip()
    return ("name_birth", f"{name}|{birth_date}")


def _build_page_layout_regions(
    extraction: Dict[str, Any],
    *,
    raw_payload: Dict[str, Any],
    page_index: int,
    asset_width: int,
    asset_height: int,
    player_offset: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    overlays: List[Dict[str, Any]] = []
    player_page_map: Dict[str, int] = {}

    def add_overlay(
        label: str,
        bbox: Optional[Dict[str, Any]],
        kind: str,
        player_index: Optional[int] = None,
        field_key: Optional[str] = None,
    ) -> None:
        if not bbox:
            return
        width = max(float(asset_width or 1), 1.0)
        height = max(float(asset_height or 1), 1.0)
        overlays.append(
            {
                "label": label,
                "kind": kind,
                "player_index": player_index,
                "field_key": field_key,
                "page_index": page_index,
                "x": int(bbox.get("x") or 0),
                "y": int(bbox.get("y") or 0),
                "width": int(bbox.get("width") or 0),
                "height": int(bbox.get("height") or 0),
                "x_pct": round((float(bbox.get("x") or 0) / width) * 100, 3),
                "y_pct": round((float(bbox.get("y") or 0) / height) * 100, 3),
                "width_pct": round((float(bbox.get("width") or 0) / width) * 100, 3),
                "height_pct": round((float(bbox.get("height") or 0) / height) * 100, 3),
            }
        )

    qianfan_layout = raw_payload.get("layout_qianfan") if isinstance(raw_payload, dict) else None
    if isinstance(qianfan_layout, dict):
        header = qianfan_layout.get("header") if isinstance(qianfan_layout.get("header"), dict) else {}
        header_bbox = header.get("bbox")
        if isinstance(header_bbox, dict):
            add_overlay(
                "Encabezado",
                {
                    "x": int((float(header_bbox.get("x") or 0) / 1000.0) * asset_width),
                    "y": int((float(header_bbox.get("y") or 0) / 1000.0) * asset_height),
                    "width": int((float(header_bbox.get("width") or 0) / 1000.0) * asset_width),
                    "height": int((float(header_bbox.get("height") or 0) / 1000.0) * asset_height),
                },
                "header",
            )
        for idx, player_payload in enumerate(qianfan_layout.get("players") or [], 1):
            if not isinstance(player_payload, dict):
                continue
            global_idx = player_offset + idx
            for source_key, kind, label, field_key in (
                ("row_bbox", "row", f"J{global_idx} fila", None),
                ("photo_bbox", "photo", f"J{global_idx} foto", "photo"),
                ("name_bbox", "field", f"J{global_idx} nombre", "name"),
                ("birth_date_bbox", "field", f"J{global_idx} fecha", "birth_date"),
                ("curp_bbox", "field", f"J{global_idx} CURP", "curp"),
            ):
                bbox = player_payload.get(source_key)
                if not isinstance(bbox, dict):
                    continue
                add_overlay(
                    label,
                    {
                        "x": int((float(bbox.get("x") or 0) / 1000.0) * asset_width),
                        "y": int((float(bbox.get("y") or 0) / 1000.0) * asset_height),
                        "width": int((float(bbox.get("width") or 0) / 1000.0) * asset_width),
                        "height": int((float(bbox.get("height") or 0) / 1000.0) * asset_height),
                    },
                    kind,
                    global_idx,
                    field_key,
                )
            player_page_map[str(global_idx)] = page_index

    players = extraction.get("players") or []
    for local_idx, player in enumerate(players, 1):
        global_idx = player_offset + local_idx
        player_page_map.setdefault(str(global_idx), page_index)
        photo_region = player.get("photo_region") if isinstance(player, dict) else None
        if isinstance(photo_region, dict):
            add_overlay(f"J{global_idx} foto", photo_region, "photo", global_idx, "photo")

    return overlays, player_page_map


def _merge_review_extractions(page_results: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any], str, Dict[str, Any]]:
    merged = _minimal_review_extraction()
    notes: List[str] = []
    confidences: List[float] = []
    page_raw: List[Dict[str, Any]] = []
    layout_regions: Dict[str, Any] = {"pages": {}, "player_page_map": {}}
    merged_players: List[Dict[str, Any]] = []
    player_offset = 0

    for page_result in page_results:
        extraction = page_result["extraction"]
        raw_payload = page_result["raw"]
        asset = page_result["asset"]
        page_index = int(asset.get("page_index") or len(page_raw) + 1)

        merged["team"] = _merge_team_payload(merged.get("team") or {}, extraction.get("team") or {})
        merged["manager"] = _merge_manager_payload(merged.get("manager"), extraction.get("manager"))

        page_players = list(extraction.get("players") or [])
        overlays, page_map = _build_page_layout_regions(
            extraction,
            raw_payload=raw_payload or {},
            page_index=page_index,
            asset_width=int(asset.get("width") or 1),
            asset_height=int(asset.get("height") or 1),
            player_offset=player_offset,
        )
        layout_regions["pages"][str(page_index)] = overlays
        layout_regions["player_page_map"].update(page_map)
        player_offset += len(page_players)
        merged_players.extend(page_players)

        confidence_value = float(extraction.get("overall_confidence") or 0.0)
        if confidence_value:
            confidences.append(confidence_value)
        note = (extraction.get("notes") or "").strip()
        if note:
            notes.append(f"P{page_index}: {note}")
        page_raw.append(
            {
                "page_index": page_index,
                "raw": raw_payload,
                "player_count": len(page_players),
            }
        )

    deduped_players: List[Dict[str, Any]] = []
    seen_players: Dict[Tuple[str, str], int] = {}
    retained_source_indices: List[int] = []
    for original_index, player in enumerate(merged_players, 1):
        key = _player_identity_key(player)
        if key[1] and key in seen_players:
            existing_index = seen_players[key]
            existing_player = deduped_players[existing_index]
            if float(player.get("confidence") or 0.0) > float(existing_player.get("confidence") or 0.0):
                deduped_players[existing_index] = player
                retained_source_indices[existing_index] = original_index
            continue
        seen_players[key] = len(deduped_players)
        deduped_players.append(player)
        retained_source_indices.append(original_index)

    original_page_map = dict(layout_regions.get("player_page_map") or {})
    layout_regions["player_page_map"] = {
        str(deduped_index): original_page_map[str(original_index)]
        for deduped_index, original_index in enumerate(retained_source_indices, 1)
        if str(original_index) in original_page_map
    }

    merged["players"] = deduped_players
    merged["overall_confidence"] = round(sum(confidences) / len(confidences), 4) if confidences else 0.0
    merged["notes"] = " | ".join(notes) if notes else merged.get("notes")
    provider = str(page_results[0].get("provider") or "local") if page_results else "local"
    raw_payload = {
        "provider": provider,
        "page_count": len(page_results),
        "pages": page_raw,
    }
    return _normalize_review_extraction(merged), raw_payload, provider, layout_regions


def _reindex_layout_regions(layout_regions: Dict[str, Any], player_offset: int) -> Dict[str, Any]:
    adjusted = {"pages": {}, "player_page_map": {}}
    for page_key, overlays in dict(layout_regions.get("pages") or {}).items():
        adjusted_overlays: List[Dict[str, Any]] = []
        for item in overlays or []:
            updated = dict(item)
            if updated.get("player_index") is not None:
                try:
                    updated["player_index"] = int(updated["player_index"]) + player_offset
                    label = str(updated.get("label") or "")
                    if label.startswith("J"):
                        suffix = label.split(" ", 1)[1] if " " in label else ""
                        updated["label"] = f"J{updated['player_index']}" + (f" {suffix}" if suffix else "")
                except Exception:
                    pass
            adjusted_overlays.append(updated)
        adjusted["pages"][str(page_key)] = adjusted_overlays
    for key, value in dict(layout_regions.get("player_page_map") or {}).items():
        try:
            adjusted["player_page_map"][str(int(key) + player_offset)] = value
        except Exception:
            adjusted["player_page_map"][str(key)] = value
    return adjusted


def _merge_layout_regions(base_layout: Dict[str, Any], incoming_layout: Dict[str, Any], player_offset: int) -> Dict[str, Any]:
    merged = {
        "pages": dict((base_layout or {}).get("pages") or {}),
        "player_page_map": dict((base_layout or {}).get("player_page_map") or {}),
    }
    adjusted_incoming = _reindex_layout_regions(incoming_layout or {}, player_offset)
    merged["pages"].update(adjusted_incoming.get("pages") or {})
    merged["player_page_map"].update(adjusted_incoming.get("player_page_map") or {})
    return merged


def _append_review_pages_to_extraction(
    base_extraction: Dict[str, Any],
    *,
    incoming_extraction: Dict[str, Any],
    incoming_raw: Dict[str, Any],
    incoming_layout: Dict[str, Any],
    existing_layout: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    merged = _normalize_review_extraction(base_extraction)
    merged["team"] = _merge_team_payload(merged.get("team") or {}, incoming_extraction.get("team") or {})
    merged["manager"] = _merge_manager_payload(merged.get("manager"), incoming_extraction.get("manager"))
    base_players = list(merged.get("players") or [])
    merged["players"] = base_players + list(incoming_extraction.get("players") or [])
    merged["overall_confidence"] = max(
        float(merged.get("overall_confidence") or 0.0),
        float(incoming_extraction.get("overall_confidence") or 0.0),
    )
    incoming_note = (incoming_extraction.get("notes") or "").strip()
    if incoming_note:
        merged["notes"] = " | ".join(part for part in [merged.get("notes"), incoming_note] if part)

    merged_layout = _merge_layout_regions(existing_layout or {}, incoming_layout or {}, len(base_players))
    combined_raw = dict(incoming_raw or {})
    existing_pages = list((incoming_raw or {}).get("pages") or [])
    if existing_pages:
        combined_raw["pages"] = existing_pages
    return _normalize_review_extraction(merged), combined_raw, merged_layout


def _load_review_asset_images(assets: List[RegistrationReviewAsset]) -> Dict[int, Image.Image]:
    loaded: Dict[int, Image.Image] = {}
    for asset in assets:
        try:
            with Image.open(_current_review_asset_path(asset.image_path)) as source:
                normalized, _metadata = normalize_ctt_template_image(source)
            loaded[int(asset.page_index)] = normalized.convert("RGB")
        except Exception:
            logger.warning("Could not load review asset image %s", asset.image_path, exc_info=True)
    return loaded


def _estimate_ctt_photo_region(
    *,
    page_index: int,
    page_player_index: int,
    image_size: Tuple[int, int],
) -> Optional[Dict[str, Any]]:
    layout = _load_ctt_layout()
    if not layout:
        return None

    page_side = "front" if int(page_index) <= 1 else "back"
    page_layout = (layout.get("pages") or {}).get(page_side) or {}
    source_slot = int(page_player_index)
    if page_side == "back":
        source_slot += 8
    try:
        left, top, right, bottom = player_photo_box(
            page_layout,
            source_slot,
            image_size,
        )
    except ValueError:
        return None
    width = right - left
    height = bottom - top
    if width < 40 or height < 40:
        return None
    return {
        "x": left,
        "y": top,
        "width": width,
        "height": height,
        "confidence": 1.0,
        "source_slot": source_slot,
    }


def _resolve_review_photo_region(
    *,
    player_payload: Dict[str, Any],
    player_index: int,
    page_index: int,
    page_player_index: int,
    image_size: Tuple[int, int],
    layout_regions: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], str]:
    binding = dict(
        ((layout_regions or {}).get("photo_bindings") or {}).get(
            str(player_index)
        )
        or {}
    )
    if binding and int(binding.get("source_page") or 0) == int(page_index):
        explicit = {
            key: int(binding.get(key) or 0)
            for key in ("x", "y", "width", "height")
        }
        if (
            explicit["width"] >= 40
            and explicit["height"] >= 40
            and explicit["x"] >= 0
            and explicit["y"] >= 0
            and explicit["x"] + explicit["width"] <= image_size[0]
            and explicit["y"] + explicit["height"] <= image_size[1]
        ):
            return {
                **explicit,
                "confidence": 1.0,
                "source_slot": int(binding.get("source_slot") or player_index),
            }, "ctt_explicit_binding"
    estimated = _estimate_ctt_photo_region(
        page_index=page_index,
        page_player_index=page_player_index,
        image_size=image_size,
    )
    if estimated:
        return estimated, "ctt_explicit"
    return None, "unavailable"


def _batch_photo_players(
    players: List[Dict[str, Any]], draft: Any
) -> List[Dict[str, Any]]:
    """Attach immutable source slots in memory, never to a saved draft."""
    source = draft.extraction if draft and isinstance(draft.extraction, dict) else {}
    source_players = source.get("players") or []
    safe_mutation = getattr(draft, "mutation_type", None) in {
        "batch_manifest_admitted", "human_field_edit"
    }
    refs = [item.get("slot_ref") for item in source_players if isinstance(item, dict)]
    safe = (
        safe_mutation and len(source_players) == len(players)
        and len(refs) == len(players) and all(isinstance(ref, str) for ref in refs)
        and len(set(refs)) == len(refs)
    )
    return [
        {**player, "_batch_source_slot": refs[idx] if safe else None}
        for idx, player in enumerate(players)
    ]


def _batch_review_photo_crops(
    players: List[Dict[str, Any]],
    assets: List[RegistrationReviewAsset],
    layout_regions: Dict[str, Any],
) -> Dict[int, Tuple[Optional[Image.Image], str, int]]:
    """Resolve exact source slots using hash-verified admitted page images."""
    pages: Dict[int, Image.Image] = {}
    grids: Dict[int, Any] = {}
    seen_pages: set[int] = set()
    source_pages = layout_regions.get("source_pages")
    if not isinstance(source_pages, list) or len(source_pages) != 2:
        return {idx: (None, "uncertain", 0) for idx in range(1, len(players) + 1)}
    for asset in assets:
        try:
            page_index = int(asset.page_index)
            if page_index in seen_pages:
                pages.pop(page_index, None)
                grids[page_index] = None
                continue
            seen_pages.add(page_index)
            if page_index not in (1, 2):
                continue
            source_page = source_pages[page_index - 1]
            if type(source_page) is not int or source_page < 1:
                continue
            source_ref = str(asset.source_ocr_run_ref or "")
            if not re.fullmatch(
                rf"batch:[0-9a-f]{{64}}:source-page:{source_page}", source_ref
            ):
                continue
            payload = _current_review_asset_path(asset.image_path).read_bytes()
            if hashlib.sha256(payload).hexdigest() != asset.sha256:
                continue
            with Image.open(io.BytesIO(payload)) as source:
                image = source.convert("RGB")
            if image.size != (int(asset.width), int(asset.height)):
                continue
            pages[page_index] = image
            grids[page_index] = prepare_batch_page(image, page_index)
        except Exception:
            logger.warning("Could not validate a batch source page", exc_info=True)
            continue
    results: Dict[int, Tuple[Optional[Image.Image], str, int]] = {}
    refs = [player.get("_batch_source_slot") for player in players]
    for idx, player in enumerate(players, 1):
        ref = player.get("_batch_source_slot")
        parsed = parse_batch_slot(ref, layout_regions.get("source_pages"))
        if not parsed or refs.count(ref) != 1:
            results[idx] = (None, "uncertain", 0)
            continue
        page_index, slot = parsed
        image, grid = pages.get(page_index), grids.get(page_index)
        if image is None or grid is None:
            results[idx] = (None, "uncertain", page_index)
            continue
        try:
            crop, status = extract_batch_photo(
                image, page_index=page_index, slot=slot, prepared=grid
            )
        except Exception:
            logger.warning("Could not validate a batch photo slot", exc_info=True)
            crop, status = None, "uncertain"
        results[idx] = (crop, status, page_index)
    return results


def _build_review_photo_artifacts(
    *,
    team_id: Any,
    players_payload: List[Dict[str, Any]],
    assets: List[RegistrationReviewAsset],
    layout_regions: Dict[str, Any],
    batch_source: bool = False,
) -> Dict[int, Dict[str, Any]]:
    photos_dir = Path(__file__).parent / "photos" / "players" / str(team_id)
    photos_dir.mkdir(parents=True, exist_ok=True)
    batch_crops = (
        _batch_review_photo_crops(players_payload, assets, layout_regions)
        if batch_source else None
    )
    loaded_pages = {} if batch_source else _load_review_asset_images(assets)
    player_page_map = dict((layout_regions or {}).get("player_page_map") or {})
    artifacts: Dict[int, Dict[str, Any]] = {}
    page_player_counters: Dict[int, int] = {}

    for idx, player_payload in enumerate(players_payload, 1):
        if batch_source:
            crop, status, page_index = batch_crops.get(idx, (None, "uncertain", 0))
            if status != "photo" or crop is None:
                continue
            buffer = io.BytesIO()
            crop.save(buffer, format="JPEG", quality=90)
            raw = buffer.getvalue()
            filename = (
                f"review_{page_index}_{idx:02d}_"
                f"{slugify_filename(player_payload.get('name'), fallback='jugador')}_"
                f"{datetime.utcnow().strftime('%Y%m%dT%H%M%S%f')}.jpg"
            )
            filepath = photos_dir / filename
            filepath.write_bytes(raw)
            artifacts[idx] = {
                "photo_path": str(filepath),
                "photo_sha256": compute_sha256_hex(raw),
                "photo_ahash": average_hash_hex(crop),
            }
            continue
        page_index = int(player_page_map.get(str(idx)) or 1)
        source_image = loaded_pages.get(page_index)
        page_player_counters[page_index] = int(page_player_counters.get(page_index) or 0) + 1
        if source_image is None:
            continue
        try:
            photo_region, _photo_mode = _resolve_review_photo_region(
                player_payload=player_payload,
                player_index=idx,
                page_index=page_index,
                page_player_index=page_player_counters[page_index],
                image_size=source_image.size,
                layout_regions=layout_regions,
            )
            if photo_region is None:
                continue
            crop = crop_player_photo(
                image=source_image,
                photo_region=photo_region,
                player_index=max(idx - 1, 0),
                total_players=max(len(players_payload), 1),
                side=f"review_p{page_index}",
            )
            if not image_has_photo_like_content(crop):
                continue
            buffer = io.BytesIO()
            crop.save(buffer, format="JPEG", quality=90)
            raw = buffer.getvalue()
            filename = (
                f"review_{page_index}_{idx:02d}_"
                f"{slugify_filename(player_payload.get('name'), fallback='jugador')}_"
                f"{datetime.utcnow().strftime('%Y%m%dT%H%M%S%f')}.jpg"
            )
            filepath = photos_dir / filename
            filepath.write_bytes(raw)
            artifacts[idx] = {
                "photo_path": str(filepath),
                "photo_sha256": compute_sha256_hex(raw),
                "photo_ahash": average_hash_hex(crop),
            }
        except Exception:
            logger.warning("Could not build review photo artifact for player idx=%s", idx, exc_info=True)
    return artifacts


def _build_review_player_photo_previews(
    *,
    session_id: UUID,
    players_payload: List[Dict[str, Any]],
    assets: List[RegistrationReviewAsset],
    layout_regions: Dict[str, Any],
    batch_source: bool = False,
) -> Dict[int, Dict[str, Any]]:
    previews_dir = review_uploads_dir / str(session_id) / "player_previews"
    previews_dir.mkdir(parents=True, exist_ok=True)
    batch_crops = (
        _batch_review_photo_crops(players_payload, assets, layout_regions)
        if batch_source else None
    )
    loaded_pages = {} if batch_source else _load_review_asset_images(assets)
    player_page_map = dict((layout_regions or {}).get("player_page_map") or {})
    previews: Dict[int, Dict[str, Any]] = {}
    page_player_counters: Dict[int, int] = {}

    for idx, player_payload in enumerate(players_payload, 1):
        if batch_source:
            crop, status, _page_index = batch_crops.get(idx, (None, "uncertain", 0))
            legacy_path = previews_dir / f"player_{idx:02d}.jpg"
            legacy_path.unlink(missing_ok=True)
            if status != "photo" or crop is None:
                previews[idx] = {"preview_status": status}
                continue
            buffer = io.BytesIO()
            crop.save(buffer, format="JPEG", quality=88)
            preview_bytes = buffer.getvalue()
            preview_digest = hashlib.sha256(preview_bytes).hexdigest()
            filepath = previews_dir / f"player_{idx:02d}-{preview_digest}.jpg"
            temp_path = previews_dir / f".player-{idx:02d}-{uuid4().hex}.tmp"
            try:
                temp_path.write_bytes(preview_bytes)
                os.replace(temp_path, filepath)
            finally:
                temp_path.unlink(missing_ok=True)
            previews[idx] = {
                "preview_path": str(filepath),
                "preview_url": (
                    _review_public_path(str(filepath))
                    + "?v=" + preview_digest[:16]
                ),
                "preview_mode": "ctt_batch_aligned",
                "preview_status": status,
            }
            continue
        page_index = int(player_page_map.get(str(idx)) or 1)
        source_image = loaded_pages.get(page_index)
        page_player_counters[page_index] = int(page_player_counters.get(page_index) or 0) + 1
        if source_image is None:
            continue
        try:
            photo_region, photo_mode = _resolve_review_photo_region(
                player_payload=player_payload,
                player_index=idx,
                page_index=page_index,
                page_player_index=page_player_counters[page_index],
                image_size=source_image.size,
                layout_regions=layout_regions,
            )
            if photo_region is None:
                continue
            crop = crop_player_photo(
                image=source_image,
                photo_region=photo_region,
                player_index=max(idx - 1, 0),
                total_players=max(len(players_payload), 1),
                side=f"review_preview_p{page_index}",
            )
            if not image_has_photo_like_content(crop):
                continue
            filepath = previews_dir / f"player_{idx:02d}.jpg"
            crop.save(filepath, format="JPEG", quality=88)
            previews[idx] = {
                "preview_path": str(filepath),
                "preview_url": _review_public_path(str(filepath)),
                "preview_mode": photo_mode,
            }
        except Exception:
            logger.warning("Could not build review photo preview for player idx=%s", idx, exc_info=True)
    return previews








def _review_event_timestamp() -> tuple[datetime, str]:
    now = datetime.utcnow()
    return now, now.replace(microsecond=0).isoformat() + "Z"


def _review_session_actor(request: Request) -> Dict[str, Any]:
    try:
        session = request.session or {}
    except Exception:
        session = {}
    user_id = str(session.get("empleado_id") or "").strip() or None
    role = str(session.get("rol") or "").strip().lower() or None
    display_name = str(session.get("nombre") or "").strip() or None
    role_assignment_id = human_field_sha256_binding(
        {
            "source": "samchat_internal_session",
            "user_id": user_id,
            "role": role,
        }
    )
    authorization_epoch = human_field_sha256_binding(
        {
            "role_assignment_id": role_assignment_id,
            "session_auth_epoch": str(
                session.get("auth_epoch")
                or session.get("login_at")
                or session.get("created_at")
                or "current"
            ),
        }
    )
    auth_context_id = human_field_sha256_binding(
        {
            "user_id": user_id,
            "role": role,
            "authentication_method": "internal_session",
            "authorization_epoch": authorization_epoch,
        }
    )
    return {
        "user_id": user_id,
        "role": role,
        "display_name": display_name,
        "session_auth_epoch": str(
            session.get("auth_epoch")
            or session.get("login_at")
            or session.get("created_at")
            or "current"
        ),
        "role_assignment_id": role_assignment_id,
        "authorization_epoch": authorization_epoch,
        "authentication_method": "internal_session",
        "authentication_assurance_level": 1,
        "auth_context_id": auth_context_id,
    }


async def _refresh_review_actor(
    db_session: AsyncSession, actor: Dict[str, Any]
) -> Dict[str, Any]:
    """Rebind the review actor to the current employee role and active state."""
    try:
        employee_id = UUID(str(actor.get("user_id") or ""))
    except (TypeError, ValueError) as exc:
        raise _review_error(
            "APPROVER_BINDING_INVALID",
            "La identidad del aprobador ya no es válida.",
            status_code=401,
        ) from exc
    result = await db_session.execute(
        text(
            """
            SELECT nombre, rol, activo, actualizado_en
            FROM empleados
            WHERE id = :empleado_id
            """
        ),
        {"empleado_id": employee_id},
    )
    row = result.mappings().first()
    if not row or row["activo"] is not True:
        raise _review_error(
            "APPROVER_ROLE_NOT_CURRENT",
            "La cuenta del aprobador no está activa.",
            status_code=409,
        )
    role = str(row["rol"] or "").strip().lower()
    if role not in {"coordinador", "admin", "superadmin", "super_admin"}:
        raise _review_error(
            "APPROVER_ROLE_NOT_ALLOWED",
            "El rol actual no autoriza correcciones registrales.",
            status_code=403,
        )
    updated_at = row["actualizado_en"]
    role_epoch = (
        updated_at.isoformat()
        if hasattr(updated_at, "isoformat")
        else str(updated_at or "unknown")
    )
    role_assignment_id = human_field_sha256_binding(
        {
            "source": "empleados",
            "user_id": str(employee_id),
            "role": role,
            "role_epoch": role_epoch,
        }
    )
    authorization_epoch = human_field_sha256_binding(
        {
            "role_assignment_id": role_assignment_id,
            "role_epoch": role_epoch,
            "session_auth_epoch": str(actor.get("session_auth_epoch") or ""),
        }
    )
    auth_context_id = human_field_sha256_binding(
        {
            "user_id": str(employee_id),
            "role": role,
            "authentication_method": actor["authentication_method"],
            "authorization_epoch": authorization_epoch,
        }
    )
    return {
        **actor,
        "user_id": str(employee_id),
        "role": role,
        "display_name": str(row["nombre"] or actor.get("display_name") or ""),
        "role_assignment_id": role_assignment_id,
        "authorization_epoch": authorization_epoch,
        "auth_context_id": auth_context_id,
    }


def _regs07_error(
    code: str,
    message: str,
    *,
    status_code: int = 409,
    extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    detail: Dict[str, Any] = {
        "success": False,
        "error": code,
        "message": message,
    }
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _regs07_json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


async def _regs07_database_snapshot(
    session: AsyncSession, entity: Team | Player
) -> Dict[str, Any]:
    if isinstance(entity, Team):
        statement = text(
            """
            SELECT regs07_team_snapshot(team)
            FROM copa_telmex_teams AS team
            WHERE team.id = :entity_id
            """
        )
    else:
        statement = text(
            """
            SELECT regs07_player_snapshot(player)
            FROM copa_telmex_players AS player
            WHERE player.id = :entity_id
            """
        )
    snapshot = (
        await session.execute(statement, {"entity_id": entity.id})
    ).scalar_one()
    return dict(snapshot)


async def _regs07_database_hash(
    session: AsyncSession, snapshot: Dict[str, Any]
) -> str:
    return str(
        (
            await session.execute(
                text(
                    """
                    SELECT regs07_snapshot_hash(CAST(:snapshot AS jsonb))
                    """
                ),
                {"snapshot": json.dumps(snapshot, ensure_ascii=False)},
            )
        ).scalar_one()
    )


def _regs07_actor_matches(
    proposal: RegistrationPostcommitMutationProposal,
    actor: Dict[str, Any],
) -> bool:
    return (
        str(proposal.proposer_principal_id) == str(actor.get("user_id") or "")
        and str(proposal.proposer_role) == str(actor.get("role") or "")
        and str(proposal.role_assignment_id)
        == str(actor.get("role_assignment_id") or "")
        and str(proposal.authorization_epoch)
        == str(actor.get("authorization_epoch") or "")
        and str(proposal.auth_context_id)
        == str(actor.get("auth_context_id") or "")
    )


async def _regs07_ctt_scope(
    session: AsyncSession,
    actor: Dict[str, Any],
    entity: Team | Player,
    updates: Dict[str, Any],
) -> bool:
    team = entity if isinstance(entity, Team) else await session.get(Team, entity.team_id)
    if team is None:
        raise _regs07_error(
            "POSTCOMMIT_ENTITY_NOT_FOUND",
            "El equipo del participante no existe.",
            status_code=404,
        )
    if not team.tournament_slug:
        return False
    from devnous.copa_telmex.ctt_report_access import enforce_ctt_roster_access

    return await enforce_ctt_roster_access(
        session,
        employee_id=actor["user_id"],
        role=actor["role"],
        roster_slug=team.tournament_slug,
        state=team.state,
        write=True,
        target_state=(updates.get("state") or "") if "state" in updates else None,
    )


def _regs07_entity_query(session: AsyncSession, model, entity_id: UUID):
    statement = select(model).where(model.id == entity_id)
    # The PostgreSQL web role is SELECT-only on these tables. The existing
    # SECURITY DEFINER projection locks and compares the row before updating it.
    if not CopaTelmexDB(session).uses_legacy_sql_boundary:
        return statement.with_for_update()
    return statement


def _regs07_check_expected_revision(
    expected_revision: int | None,
    current_revision: int,
    *,
    scoped_ctt: bool,
) -> None:
    if expected_revision is None:
        if scoped_ctt:
            raise _regs07_error(
                "POSTCOMMIT_REVISION_REQUIRED",
                "Vuelve a abrir la ficha para cargar la revisión vigente.",
                status_code=428,
            )
    elif expected_revision != current_revision:
        raise _regs07_error(
            "STALE_POSTCOMMIT_BASE",
            "La ficha cambió. Recárgala y vuelve a revisar tu corrección.",
        )


def _regs07_expected_revision(form_data) -> int | None:
    provided = form_data.get("expected_revision")
    if provided is None:
        return None
    revision = int(str(provided))
    if revision < 0:
        raise ValueError("invalid expected revision")
    return revision


def _raise_regs07_write_error(exc: DBAPIError, action: str) -> None:
    diagnostic = str(exc.orig)
    if "CTT legacy cannot mutate protected v2 evidence" in diagnostic:
        raise _regs07_error(
            "POSTCOMMIT_PROTECTED_CAPTURE",
            "Esta captura protegida requiere un flujo de corrección autorizado.",
        ) from None
    if "CTT legacy successor stale" in diagnostic:
        raise _regs07_error(
            "STALE_POSTCOMMIT_BASE",
            "La ficha cambió. Recárgala y vuelve a revisar tu corrección.",
        ) from None
    _raise_dashboard_internal_error(action)


async def _execute_regs07_mutation(
    *,
    request: Request,
    entity_type: str,
    entity_id: UUID,
    mutation_type: str,
    updates: Dict[str, Any],
    mutation_reason: str,
    mutation_request_id: UUID,
    expected_revision: int | None = None,
) -> Dict[str, Any]:
    """Create and atomically project one double-receipt post-commit successor."""
    actor = _review_session_actor(request)
    model = Team if entity_type == "TEAM" else Player
    allowed_fields = (
        TEAM_EDIT_FIELDS
        if mutation_type == "EDIT_TEAM"
        else (
            PLAYER_EDIT_FIELDS
            if mutation_type == "EDIT_PLAYER"
            else PLAYER_VERIFY_FIELDS
        )
    )
    if not updates or set(updates) - set(allowed_fields):
        raise _regs07_error(
            "POSTCOMMIT_FIELD_SCOPE_DENIED",
            "La mutación contiene campos no autorizados.",
        )
    mutation_reason = " ".join(str(mutation_reason or "").split())
    if not 5 <= len(mutation_reason) <= 500:
        raise _regs07_error(
            "POSTCOMMIT_REASON_REQUIRED",
            "Describe el motivo de la modificación (5 a 500 caracteres).",
            status_code=400,
        )

    proposal: RegistrationPostcommitMutationProposal
    decision: Optional[RegistrationPostcommitMutationDecision] = None
    async with async_session_maker() as session:
        actor = await _refresh_review_actor(session, actor)
        result = await session.execute(_regs07_entity_query(session, model, entity_id))
        entity = result.scalar_one_or_none()
        if entity is None:
            raise _regs07_error(
                "POSTCOMMIT_ENTITY_NOT_FOUND",
                "El equipo o jugador no existe.",
                status_code=404,
            )
        scoped_ctt = await _regs07_ctt_scope(session, actor, entity, updates)
        if isinstance(entity, Player) and entity.governance_state not in {
            "ACTIVE",
            "LEGACY_ACTIVE",
        }:
            raise _regs07_error(
                "POSTCOMMIT_ENTITY_NOT_COMMITTED",
                "El jugador todavía no es una entidad comprometida.",
            )
        base_snapshot = await _regs07_database_snapshot(session, entity)
        base_snapshot_hash = await _regs07_database_hash(session, base_snapshot)
        if (
            int(entity.postcommit_revision or 0) < 1
            or str(entity.postcommit_snapshot_hash or "")
            != base_snapshot_hash
        ):
            raise _regs07_error(
                "POSTCOMMIT_BASE_INTEGRITY_FAILED",
                "La proyección comprometida no coincide con su hash vigente.",
            )
        proposed_snapshot = copy.deepcopy(base_snapshot)
        for field, value in updates.items():
            proposed_snapshot[field] = _regs07_json_value(value)
        changes = postcommit_changed_fields(base_snapshot, proposed_snapshot)
        if changes or expected_revision is None:
            _regs07_check_expected_revision(
                expected_revision,
                int(entity.postcommit_revision),
                scoped_ctt=scoped_ctt,
            )
        if not changes:
            return {
                "success": True,
                "message": "La entidad ya tenía exactamente esos valores.",
                "idempotent": True,
                "revision": int(entity.postcommit_revision),
            }
        proposed_snapshot_hash = await _regs07_database_hash(
            session, proposed_snapshot
        )
        proposal_id = postcommit_proposal_id_for(
            mutation_request_id, entity_type, entity_id
        )
        existing = (
            await session.execute(
                select(RegistrationPostcommitMutationProposal).where(
                    RegistrationPostcommitMutationProposal.mutation_request_id
                    == mutation_request_id
                )
            )
        ).scalar_one_or_none()
        team_id = entity.id if isinstance(entity, Team) else entity.team_id
        if existing is not None:
            same_request = (
                existing.id == proposal_id
                and existing.entity_type == entity_type
                and existing.entity_id == entity_id
                and existing.mutation_type == mutation_type
                and existing.base_snapshot_hash == base_snapshot_hash
                and existing.proposed_snapshot_hash == proposed_snapshot_hash
                and existing.field_change_set_hash
                == postcommit_sha256_binding(changes)
            )
            if not same_request:
                raise _regs07_error(
                    "POSTCOMMIT_REQUEST_ID_CONFLICT",
                    "El identificador de solicitud ya está ligado a otra mutación.",
                )
            completed = (
                await session.execute(
                    select(RegistrationPostcommitMutationExecution).where(
                        RegistrationPostcommitMutationExecution.proposal_id
                        == existing.id
                    )
                )
            ).scalar_one_or_none()
            if completed is not None:
                return {
                    "success": True,
                    "message": "La modificación ya había sido aplicada.",
                    "idempotent": True,
                    "revision": existing.proposed_revision,
                    "receipt_id": completed.finality_receipt_id,
                }
            proposal = existing
            decision = (
                await session.execute(
                    select(RegistrationPostcommitMutationDecision).where(
                        RegistrationPostcommitMutationDecision.proposal_id
                        == existing.id
                    )
                )
            ).scalar_one_or_none()
        else:
            proposal = RegistrationPostcommitMutationProposal(
                id=proposal_id,
                mutation_request_id=mutation_request_id,
                entity_type=entity_type,
                entity_id=entity_id,
                team_id=team_id,
                mutation_type=mutation_type,
                base_revision=int(entity.postcommit_revision),
                proposed_revision=int(entity.postcommit_revision) + 1,
                base_snapshot=base_snapshot,
                base_snapshot_hash=base_snapshot_hash,
                proposed_snapshot=proposed_snapshot,
                proposed_snapshot_hash=proposed_snapshot_hash,
                field_changes=changes,
                field_change_set_hash=postcommit_sha256_binding(changes),
                mutation_reason=mutation_reason,
                mutation_reason_binding=postcommit_sha256_binding(
                    {"domain": "REG-S07", "reason": mutation_reason}
                ),
                source_evidence_binding=postcommit_source_evidence_binding(
                    entity
                ),
                proposer_principal_id=actor["user_id"],
                proposer_role=actor["role"],
                role_assignment_id=actor["role_assignment_id"],
                authorization_epoch=actor["authorization_epoch"],
                authentication_method=actor["authentication_method"],
                authentication_assurance_level=actor[
                    "authentication_assurance_level"
                ],
                auth_context_id=actor["auth_context_id"],
            )
            session.add(proposal)
            await session.commit()

    client = RegistrationGovernanceClient.from_environment()
    if decision is None:
        try:
            gate_response = await client.adjudicate_postcommit_mutation(
                build_postcommit_gate_request(proposal)
            )
        except RegistrationGovernanceDenied as exc:
            raise _regs07_error(
                exc.reason_code,
                "Zaubern no autorizó la modificación; no se cambió la entidad.",
                extra={"reason_code": exc.reason_code},
            ) from exc
        async with async_session_maker() as session:
            existing_decision = (
                await session.execute(
                    select(RegistrationPostcommitMutationDecision).where(
                        RegistrationPostcommitMutationDecision.proposal_id
                        == proposal.id
                    )
                )
            ).scalar_one_or_none()
            if existing_decision is None:
                decision = build_postcommit_decision_row(
                    proposal.id, gate_response
                )
                session.add(decision)
                await session.commit()
            else:
                decision = existing_decision
    if decision is None or decision.decision != "AUTHORIZE_POSTCOMMIT_MUTATION":
        raise _regs07_error(
            "POSTCOMMIT_MUTATION_NOT_AUTHORIZED",
            "La política exige revisión adicional o denegó la modificación.",
            extra={"reason_codes": list(decision.reason_codes if decision else [])},
        )

    async with async_session_maker() as session:
        copa_db = CopaTelmexDB(session)
        proposal = (
            await session.execute(
                select(RegistrationPostcommitMutationProposal).where(
                    RegistrationPostcommitMutationProposal.id == proposal.id
                )
            )
        ).scalar_one()
        decision = (
            await session.execute(
                select(RegistrationPostcommitMutationDecision).where(
                    RegistrationPostcommitMutationDecision.proposal_id
                    == proposal.id
                )
            )
        ).scalar_one()
        result = await session.execute(_regs07_entity_query(session, model, entity_id))
        entity = result.scalar_one_or_none()
        if entity is None:
            raise _regs07_error(
                "POSTCOMMIT_ENTITY_NOT_FOUND",
                "La entidad dejó de existir antes de ejecutar la decisión.",
                status_code=404,
            )
        current_actor = await _refresh_review_actor(
            session, _review_session_actor(request)
        )
        if not _regs07_actor_matches(proposal, current_actor):
            raise _regs07_error(
                "POSTCOMMIT_ACTOR_AUTHORITY_CHANGED",
                "La autoridad actual del operador cambió; solicita otra decisión.",
            )
        if scoped_ctt and copa_db.uses_legacy_sql_boundary:
            team_id = entity.id if isinstance(entity, Team) else entity.team_id
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:team_key, 0))"),
                {"team_key": f"samchat.ctt-roster:{team_id}"},
            )
            await session.refresh(entity)
        final_scope = await _regs07_ctt_scope(session, current_actor, entity, updates)
        if final_scope != scoped_ctt:
            raise _regs07_error(
                "POSTCOMMIT_ACTOR_AUTHORITY_CHANGED",
                "El alcance de la edición cambió; vuelve a abrir la ficha.",
            )
        current_snapshot = await _regs07_database_snapshot(session, entity)
        current_hash = await _regs07_database_hash(session, current_snapshot)
        cas_succeeded = (
            int(entity.postcommit_revision or 0) == proposal.base_revision
            and str(entity.postcommit_snapshot_hash or "")
            == proposal.base_snapshot_hash
            and current_hash == proposal.base_snapshot_hash
            and current_snapshot == dict(proposal.base_snapshot)
        )
        if not cas_succeeded:
            raise _regs07_error(
                "STALE_POSTCOMMIT_BASE",
                "La entidad cambió después de la adjudicación; no se aplicó nada.",
            )
        database_transaction_id = "postgres-tx:" + str(
            (await session.execute(text("SELECT txid_current()"))).scalar_one()
        )
        if not copa_db.uses_legacy_sql_boundary:
            for field, value in updates.items():
                setattr(entity, field, value)
            entity.postcommit_revision = proposal.proposed_revision
            entity.postcommit_snapshot_hash = proposal.proposed_snapshot_hash
        try:
            finality_response = await client.finalize_postcommit_mutation(
                build_postcommit_finality_request(
                    proposal=proposal,
                    decision=decision,
                    actual_projection_hash=proposal.proposed_snapshot_hash,
                    database_transaction_id=database_transaction_id,
                    cas_succeeded=True,
                )
            )
        except RegistrationGovernanceDenied as exc:
            await session.rollback()
            raise _regs07_error(
                exc.reason_code,
                "Zaubern no confirmó la proyección; no se guardó ningún cambio.",
                extra={"reason_code": exc.reason_code},
            ) from exc
        execution_id = postcommit_execution_id_for(proposal.id)
        execution = build_postcommit_execution_row(
            execution_id=execution_id,
            proposal_id=proposal.id,
            decision_id=decision.id,
            database_transaction_id=database_transaction_id,
            response=finality_response,
        )
        capability = issue_postcommit_persistence_capability(
            proposal=proposal,
            decision=decision,
            finality_response=finality_response,
            execution_id=execution_id,
        )
        copa_db.bind_postcommit_authority(capability)
        session.add(execution)
        await session.flush([execution])
        with session.no_autoflush:
            await session.execute(
                text(
                    """
                    SELECT set_config(
                        'samchat.regs07_execution_id',
                        :execution_id,
                        true
                    )
                    """
                ),
                {"execution_id": str(execution_id)},
            )
        if copa_db.uses_legacy_sql_boundary:
            await copa_db.apply_postcommit_projection(
                entity,
                base_revision=proposal.base_revision,
                base_hash=proposal.base_snapshot_hash,
                updates=updates,
            )
        else:
            await session.flush([entity])
        await session.commit()
        return {
            "success": True,
            "message": (
                "Equipo actualizado con versión y recibos de gobernanza."
                if entity_type == "TEAM"
                else (
                    "Jugador verificado con versión y recibos de gobernanza."
                    if mutation_type == "VERIFY_PLAYER"
                    else "Jugador actualizado con versión y recibos de gobernanza."
                )
            ),
            "revision": proposal.proposed_revision,
            "decision_receipt_id": decision.receipt_id,
            "finality_receipt_id": execution.finality_receipt_id,
        }


def _redact_email(value: Optional[str]) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "@" not in text:
        return "***"
    local, domain = text.split("@", 1)
    local_hint = local[:1] if local else "*"
    return f"{local_hint}***@***"


def _redact_curp(value: Optional[str]) -> str:
    cleaned = "".join(ch for ch in str(value or "").strip().upper() if ch.isalnum())
    if not cleaned:
        return ""
    if len(cleaned) <= 4:
        return "***"
    return f"{cleaned[:4]}***{cleaned[-2:]}"


def _redact_birth_date(value: Optional[str]) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parsed = _parse_birth_date(text)
    if parsed is not None:
        return f"{parsed.year}-**-**"
    parts = [part for part in text.replace(".", "/").replace("-", "/").split("/") if part]
    if len(parts) == 3 and parts[-1].isdigit():
        return f"{parts[-1]}-**-**"
    return "****-**-**"


def _redact_review_value(field_path: str, value: Any) -> Any:
    if value is None:
        return None
    text = str(value).strip()
    field = str(field_path or "").lower()
    if "curp" in field:
        return _redact_curp(text)
    if "email" in field:
        return _redact_email(text)
    if "birth_date" in field or "fecha" in field:
        return _redact_birth_date(text)
    if ".name" in field or field.endswith("name"):
        return "***"
    return text[:80] if len(text) > 80 else text


def _log_registration_review_event(event_name: str, *, session_id: Any, status: str, extra: Optional[Dict[str, Any]] = None) -> None:
    payload = {
        "event": event_name,
        "session_id": str(session_id),
        "status": status,
    }
    if isinstance(extra, dict):
        payload.update(extra)
    logger.info(
        "registration_review_event event=%s session_id=%s status=%s details=%s",
        payload["event"],
        payload["session_id"],
        payload["status"],
        {k: v for k, v in payload.items() if k not in {"event", "session_id", "status"}},
    )


def _review_audit_state(validation: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(validation, dict) and isinstance(validation.get("audit"), dict):
        audit = copy.deepcopy(validation["audit"])
    else:
        audit = {}
    audit.setdefault("field_corrections", [])
    audit.setdefault("edit_events", [])
    audit.setdefault("commit_events", [])
    return audit


def _attach_review_audit(validation: Dict[str, Any], audit: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    updated = dict(validation or {})
    updated["audit"] = _review_audit_state({"audit": audit} if isinstance(audit, dict) else None)
    return updated


def _build_review_extraction_metadata(
    raw_payload: Optional[Dict[str, Any]],
    extraction: Dict[str, Any],
    *,
    review_session: Optional[RegistrationReviewSession] = None,
    assets: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    raw = raw_payload if isinstance(raw_payload, dict) else {}
    backend = raw.get("backend") if isinstance(raw.get("backend"), dict) else {}
    layout = raw.get("layout") if isinstance(raw.get("layout"), dict) else {}
    pages = list(raw.get("pages") or []) if isinstance(raw.get("pages"), list) else []
    _, extracted_at_iso = _review_event_timestamp()
    return {
        "provider": str(raw.get("provider") or backend.get("provider") or getattr(review_session, "provider", None) or "unknown"),
        "pipeline": str(
            backend.get("pipeline")
            or raw.get("response_source")
            or backend.get("layout_provider")
            or layout.get("provider")
            or "unknown"
        ),
        "model": str(backend.get("model") or raw.get("model") or "unknown"),
        "extracted_at": str(raw.get("extracted_at") or extracted_at_iso),
        "source_asset_count": len(list(assets or [])),
        "page_count": len(pages) or len(list(assets or [])) or int(raw.get("page_count") or 0),
        "overall_confidence": float(extraction.get("overall_confidence") or 0.0),
        "schema_version": str(raw.get("schema_version") or "registration_review_v1"),
        "fallback_used": bool(raw.get("fallback_used") or bool(raw.get("error"))),
    }


def _extract_correction_items(
    before: Any,
    after: Any,
    *,
    path: str = "",
) -> List[Dict[str, Any]]:
    changes: List[Dict[str, Any]] = []
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before.keys()) | set(after.keys())):
            next_path = f"{path}.{key}" if path else str(key)
            changes.extend(_extract_correction_items(before.get(key), after.get(key), path=next_path))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        max_len = max(len(before), len(after))
        for idx in range(max_len):
            left = before[idx] if idx < len(before) else None
            right = after[idx] if idx < len(after) else None
            changes.extend(_extract_correction_items(left, right, path=f"{path}[{idx}]"))
        return changes
    if before == after:
        return changes
    changes.append(
        {
            "path": path or "root",
            "before": before,
            "after": after,
        }
    )
    return changes


def _build_field_corrections(
    before_extraction: Dict[str, Any],
    after_extraction: Dict[str, Any],
    *,
    actor: Dict[str, Optional[str]],
    changed_at: str,
) -> List[Dict[str, Any]]:
    raw_changes = _extract_correction_items(
        _normalize_review_extraction(before_extraction),
        _normalize_review_extraction(after_extraction),
    )
    corrections: List[Dict[str, Any]] = []
    for item in raw_changes:
        before_value = item.get("before")
        after_value = item.get("after")
        if before_value == after_value:
            continue
        corrections.append(
            {
                "path": item["path"],
                "before": before_value,
                "after": after_value,
                "changed_by": actor.get("user_id"),
                "changed_role": actor.get("role"),
                "changed_at": changed_at,
                "source": "manual_review",
            }
        )
    return corrections


def _build_commit_audit_envelope(
    *,
    review_session: RegistrationReviewSession,
    draft: RegistrationReviewDraft,
    actor: Dict[str, Optional[str]],
    validation: Dict[str, Any],
    extraction: Dict[str, Any],
    outcome: str,
    commit_request_id: str,
    approved_at: str,
) -> Dict[str, Any]:
    audit = _review_audit_state(validation)
    return {
        "session_id": str(review_session.id),
        "draft_id": str(getattr(draft, "id", "") or ""),
        "commit_request_id": commit_request_id,
        "approved_by": {
            "user_id": actor.get("user_id"),
            "role": actor.get("role"),
            "display_name": actor.get("display_name"),
        },
        "approved_at": approved_at,
        "source_asset_ids": [str(getattr(asset, "id", "") or "") for asset in list(review_session.assets or [])],
        "validation_snapshot": {
            "ready_to_commit": bool(validation.get("ready_to_commit")),
            "blockers": copy.deepcopy(validation.get("blockers") or []),
            "warnings": copy.deepcopy(validation.get("warnings") or []),
        },
        "field_corrections_count": len(audit.get("field_corrections") or []),
        "players_count": len(list(extraction.get("players") or [])),
        "team_name": (extraction.get("team") or {}).get("name"),
        "extraction_metadata": copy.deepcopy(audit.get("extraction_metadata") or {}),
        "outcome": outcome,
    }




def _apply_review_form_edits(form_data: Any, base_extraction: Dict[str, Any]) -> Dict[str, Any]:
    extraction = _normalize_review_extraction(base_extraction)
    team = extraction.setdefault("team", {})
    existing_manager = extraction.get("manager") if isinstance(extraction.get("manager"), dict) else None
    manager = dict(existing_manager or {})
    manager_keys_present = any(key in form_data for key in ("manager_name", "manager_phone", "manager_email", "manager_role"))

    for key in ("name", "category", "gender", "league", "municipality", "state"):
        form_key = f"team_{key}"
        if form_key not in form_data:
            continue
        value = (form_data.get(form_key) or "").strip()
        team[key] = value or None
    if "team_name" in form_data:
        team["name"] = (form_data.get("team_name") or "").strip()

    if "manager_name" in form_data:
        manager["name"] = (form_data.get("manager_name") or "").strip()
    if "manager_phone" in form_data:
        manager["phone"] = (form_data.get("manager_phone") or "").strip() or None
    if "manager_email" in form_data:
        manager["email"] = (form_data.get("manager_email") or "").strip() or None
    if "manager_role" in form_data:
        manager["role"] = (form_data.get("manager_role") or "").strip() or "delegado"
    extraction["manager"] = manager if manager or existing_manager or manager_keys_present else None

    if "notes" in form_data:
        extraction["notes"] = (form_data.get("notes") or "").strip() or None

    existing_players = list(extraction.get("players") or [])
    player_count = int(form_data.get("player_count") or len(existing_players) or 0) if "player_count" in form_data else len(existing_players)
    updated_players: List[Dict[str, Any]] = []
    for idx in range(player_count):
        existing = dict(existing_players[idx]) if idx < len(existing_players) else {}
        name_key = f"player_{idx}_name"
        birth_date_key = f"player_{idx}_birth_date"
        curp_key = f"player_{idx}_curp"
        needs_review_key = f"player_{idx}_needs_review"
        row_keys_present = any(key in form_data for key in (name_key, birth_date_key, curp_key, needs_review_key))

        if name_key in form_data:
            existing["name"] = (form_data.get(name_key) or "").strip()
        if birth_date_key in form_data:
            existing["birth_date"] = (form_data.get(birth_date_key) or "").strip() or None
        if curp_key in form_data:
            existing["curp"] = (form_data.get(curp_key) or "").strip().upper() or None
        # REG-S05: review/eligibility state is derived, never human-editable.
        if "needs_review" not in existing:
            existing["needs_review"] = False
        updated_players.append(existing)
    extraction["players"] = updated_players
    return _normalize_review_extraction(extraction)


async def _store_review_uploads(
    session_id: UUID,
    uploads: List[Any],
    *,
    start_index: int = 1,
    storage_namespace: Optional[str] = None,
) -> List[Dict[str, Any]]:
    session_dir = review_uploads_dir / str(session_id)
    if storage_namespace:
        session_dir = session_dir / storage_namespace
    session_dir.mkdir(parents=True, exist_ok=True)
    stored_assets: List[Dict[str, Any]] = []

    for upload in uploads:
        if not getattr(upload, "filename", None):
            continue
        payload = await _read_upload_limited(upload)
        if not payload:
            continue

        extension = _validate_review_upload_metadata(upload, payload)
        remaining_slots = REVIEW_SESSION_MAX_FILES - len(stored_assets) - (start_index - 1)
        if remaining_slots <= 0:
            raise _review_error(
                "too_many_files",
                f"Solo se permiten hasta {REVIEW_SESSION_MAX_FILES} páginas por revisión.",
            )

        if extension == ".pdf":
            stored_assets.extend(
                _render_pdf_review_assets(
                    session_dir,
                    payload,
                    start_page_index=start_index + len(stored_assets),
                    remaining_slots=remaining_slots,
                )
            )
            continue

        width, height = _validate_review_image_payload(payload)
        page_index = start_index + len(stored_assets)
        output_path = session_dir / f"page-{page_index:02d}{extension}"
        output_path.write_bytes(payload)
        stored_assets.append(
            {
                "page_index": page_index,
                "image_path": str(output_path),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "width": width,
                "height": height,
            }
        )
    return stored_assets


async def _run_review_ocr(primary_image_path: str) -> tuple[Dict[str, Any], Dict[str, Any], str]:
    image_bytes = Path(primary_image_path).read_bytes()

    if review_ocr_provider in {"anthropic", "claude_structured", "claude_vision"} and review_ocr_agent is not None:
        try:
            extraction = await review_ocr_agent.extract_registration_form_structured(image_bytes)
            extraction_dict = extraction.model_dump(mode="json")
            team_name = str(((extraction_dict.get("team") or {}).get("name") or "")).strip().lower()
            if team_name == "error" and not list(extraction_dict.get("players") or []):
                raise RuntimeError(str(extraction_dict.get("notes") or "Anthropic structured OCR failed"))
            raw_payload = {
                "provider": "anthropic",
                "backend": {"provider": "anthropic"},
                "response_source": "ocr_agent",
            }
            return _normalize_review_extraction(extraction_dict), raw_payload, "anthropic"
        except Exception:
            logger.warning("Review OCR via Anthropic failed; falling back to local OCR", exc_info=True)

    extraction_dict, raw_payload = await review_ocr_runner.extract_registration_form_from_bytes_async(
        image_bytes
    )
    if extraction_dict:
        normalized = _normalize_review_extraction(extraction_dict)
        provider = str((raw_payload or {}).get("backend", {}).get("provider") or "local")
        failure_note = _backend_failure_note(raw_payload)
        if failure_note and not _review_extraction_has_signal(normalized):
            return _minimal_review_extraction(note=failure_note), raw_payload or {}, provider
        if failure_note:
            normalized = _normalize_review_extraction(normalized, note=failure_note)
        return normalized, raw_payload or {}, provider

    raw = raw_payload or {}
    note = _backend_failure_note(raw_payload) or str(raw.get("error") or "OCR no disponible para esta imagen.")
    return _minimal_review_extraction(note=note), raw, "local"


async def _process_review_assets(assets: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any], str, Dict[str, Any]]:
    page_results: List[Dict[str, Any]] = []
    for asset in assets:
        extraction, raw_payload, provider = await _run_review_ocr(asset["image_path"])
        page_results.append(
            {
                "asset": asset,
                "extraction": extraction,
                "raw": raw_payload,
                "provider": provider,
            }
        )
    return _merge_review_extractions(page_results)


def _prepare_review_draft_values(
    review_session: RegistrationReviewSession,
    extraction: Dict[str, Any],
    raw_payload: Dict[str, Any],
    *,
    layout_regions: Optional[Dict[str, Any]] = None,
    preserve_edits: bool = False,
    base_draft: Optional[RegistrationReviewDraft] = None,
) -> Dict[str, Any]:
    validation = _build_review_commit_validation(
        extraction,
        _build_review_validation(extraction, raw_payload=raw_payload),
        review_session=review_session,
    )
    draft = base_draft or review_session.draft

    existing_audit = _review_audit_state(
        draft.validation if draft and isinstance(draft.validation, dict) else None
    )
    extraction_metadata = _build_review_extraction_metadata(
        raw_payload,
        extraction,
        review_session=review_session,
        assets=list(review_session.assets or []),
    )
    existing_audit["extraction_metadata"] = extraction_metadata
    validation = _attach_review_audit(validation, existing_audit)

    raw_payload = dict(raw_payload or {})
    raw_payload["extraction_metadata"] = extraction_metadata

    review_edits = (
        draft.review_edits
        if preserve_edits and draft and isinstance(draft.review_edits, dict)
        else extraction
    )
    return {
        "ocr_raw": raw_payload,
        "extraction": extraction,
        "review_edits": review_edits,
        "validation": validation,
        "layout_regions": layout_regions
        or (raw_payload.get("layout") if isinstance(raw_payload, dict) else None),
        "overall_confidence": float(extraction.get("overall_confidence") or 0.0),
        "needs_review": bool(validation.get("needs_review")),
    }


async def _upsert_review_draft(
    db_session: AsyncSession,
    review_session: RegistrationReviewSession,
    extraction: Dict[str, Any],
    raw_payload: Dict[str, Any],
    *,
    layout_regions: Optional[Dict[str, Any]] = None,
    preserve_edits: bool = False,
    mutation_type: str = "ocr_processed",
    actor_id: Optional[str] = None,
) -> RegistrationReviewDraft:
    values = _prepare_review_draft_values(
        review_session,
        extraction,
        raw_payload,
        layout_regions=layout_regions,
        preserve_edits=preserve_edits,
    )
    successor = await append_draft_version(
        db_session,
        review_session,
        mutation_type=mutation_type,
        actor_id=actor_id,
        expected_draft=review_session.draft,
        **values,
    )

    detected_provider = None
    governed_raw_payload = values["ocr_raw"]
    if isinstance(governed_raw_payload, dict):
        detected_provider = (
            governed_raw_payload.get("provider")
            or (
                (governed_raw_payload.get("backend") or {}).get("provider")
                if isinstance(governed_raw_payload.get("backend"), dict)
                else None
            )
        )
    review_session.provider = str(detected_provider or review_session.provider or review_ocr_provider or "local")
    review_session.status = "ready"
    review_session.error_message = None
    return successor

# Serve tournament frontends with SPA fallback
copa_america_dist_dir = Path(__file__).parent / "goal-fest-page" / "dist"
if copa_america_dist_dir.exists():
    logger.info("✅ Copa Club America frontend available at /copa-america")
else:
    logger.warning("⚠️ Copa Club America dist not found at %s", copa_america_dist_dir)

_copatelmex_root = Path(__file__).parent
_copatelmex_active_dist_dir = _copatelmex_root / "copatelmex" / "dist"
_copatelmex_backup_dist_candidates = sorted(
    _copatelmex_root.glob("copatelmex.backup-*/dist"),
    reverse=True,
)
copa_telmex_dist_dir = _resolve_dist_dir(
    _copatelmex_active_dist_dir,
    Path(os.getenv("COPA_TELMEX_DIST_DIR")).expanduser()
    if os.getenv("COPA_TELMEX_DIST_DIR")
    else None,
    *_copatelmex_backup_dist_candidates,
)
if copa_telmex_dist_dir:
    logger.info("✅ Copa Telmex frontend available at /telmex from %s", copa_telmex_dist_dir)
else:
    logger.warning(
        "⚠️ Copa Telmex dist not found. Checked %s and %d backup candidates",
        _copatelmex_active_dist_dir,
        len(_copatelmex_backup_dist_candidates),
    )


_SPA_ASSET_EXTENSIONS = {
    ".js",
    ".css",
    ".png",
    ".jpg",
    ".jpeg",
    ".svg",
    ".webp",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".map",
}


def _resolve_spa_file(dist_dir: Path, path: str) -> Path:
    """Resolve a file in a Vite/React dist folder with safe SPA fallback.

    Rules:
    - If the requested file exists, serve it.
    - If the path looks like a static asset (has an extension) but doesn't exist, return 404
      (do not fall back to index.html; this avoids broken caching/content-types).
    - Otherwise, fall back to index.html (client-side routing).
    """
    dist_root = dist_dir.resolve()
    index_file = dist_root / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=404, detail="Frontend index.html not deployed")

    clean_path = path.lstrip("/")
    if clean_path:
        requested_file = (dist_root / clean_path).resolve()
        try:
            requested_file.relative_to(dist_root)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Invalid path") from exc
        if requested_file.is_file():
            return requested_file

        # If it looks like an asset request, missing assets should be a hard 404.
        # Vite typically serves hashed bundles under `assets/`.
        if clean_path.startswith("assets/") or requested_file.suffix.lower() in _SPA_ASSET_EXTENSIONS:
            raise HTTPException(status_code=404, detail="File not found")

    return index_file


@app.get("/copa-america", include_in_schema=False)
@app.get("/copa-america/", include_in_schema=False)
@app.get("/copa-america/{path:path}", include_in_schema=False)
async def copa_america_spa(path: str = ""):
    if not copa_america_dist_dir.exists():
        raise HTTPException(status_code=404, detail="Copa America frontend not deployed")
    target = _resolve_spa_file(copa_america_dist_dir, path)
    headers = {}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-store"
    elif target.suffix.lower() in _SPA_ASSET_EXTENSIONS or "assets" in target.parts:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


@app.get("/assistant", include_in_schema=False)
@app.get("/assistant/", include_in_schema=False)
@app.get("/assistant/{path:path}", include_in_schema=False)
async def assistant_spa_alias(request: Request, path: str = ""):
    """Enterprise assistant alias without tournament-specific URL segment."""
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/assistant")
    if _is_session_empleado_role(request):
        return RedirectResponse(url="/panel", status_code=307)
    if not copa_america_dist_dir.exists():
        raise HTTPException(status_code=404, detail="Assistant frontend not deployed")
    assistant_path = f"assistant/{path.lstrip('/')}" if path else "assistant"
    target = _resolve_spa_file(copa_america_dist_dir, assistant_path)
    headers = {}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-store"
    elif target.suffix.lower() in _SPA_ASSET_EXTENSIONS or "assets" in target.parts:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


@app.get("/RAG", include_in_schema=False)
@app.get("/RAG/", include_in_schema=False)
@app.get("/RAG/{path:path}", include_in_schema=False)
@app.get("/rag", include_in_schema=False)
@app.get("/rag/", include_in_schema=False)
@app.get("/rag/{path:path}", include_in_schema=False)
async def rag_spa_alias(request: Request, path: str = ""):
    """Enterprise RAG console alias at root."""
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/RAG")
    if not copa_america_dist_dir.exists():
        raise HTTPException(status_code=404, detail="RAG frontend not deployed")
    rag_path = f"RAG/{path.lstrip('/')}" if path else "RAG"
    target = _resolve_spa_file(copa_america_dist_dir, rag_path)
    headers = {}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-store"
    elif target.suffix.lower() in _SPA_ASSET_EXTENSIONS or "assets" in target.parts:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


@app.get("/admin", include_in_schema=False)
@app.get("/admin/", include_in_schema=False)
async def admin_spa_alias(request: Request):
    """Enterprise admin console alias at root."""
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/admin")
    if not copa_america_dist_dir.exists():
        raise HTTPException(status_code=404, detail="Admin frontend not deployed")
    target = _resolve_spa_file(copa_america_dist_dir, "admin")
    headers = {}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-store"
    elif target.suffix.lower() in _SPA_ASSET_EXTENSIONS or "assets" in target.parts:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


@app.get("/folders", include_in_schema=False)
@app.get("/folders/", include_in_schema=False)
@app.get("/folders/{path:path}", include_in_schema=False)
async def folders_spa_alias(request: Request, path: str = ""):
    """Enterprise folders console alias at root."""
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/folders")
    if not copa_america_dist_dir.exists():
        raise HTTPException(status_code=404, detail="Folders frontend not deployed")
    folders_path = f"folders/{path.lstrip('/')}" if path else "folders"
    target = _resolve_spa_file(copa_america_dist_dir, folders_path)
    headers = {}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-store"
    elif target.suffix.lower() in _SPA_ASSET_EXTENSIONS or "assets" in target.parts:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


@app.get("/operations", include_in_schema=False)
@app.get("/operations/", include_in_schema=False)
@app.get("/operations/{path:path}", include_in_schema=False)
async def operations_spa_alias(request: Request, path: str = ""):
    """Enterprise operaciones BI console (analytics dashboard)."""
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/operations/analytics")
    if not copa_america_dist_dir.exists():
        raise HTTPException(status_code=404, detail="Operations frontend not deployed")
    operations_path = f"operations/{path.lstrip('/')}" if path else "operations"
    target = _resolve_spa_file(copa_america_dist_dir, operations_path)
    headers = {}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-store"
    elif target.suffix.lower() in _SPA_ASSET_EXTENSIONS or "assets" in target.parts:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


@app.get("/finance", include_in_schema=False)
@app.get("/finance/", include_in_schema=False)
async def finance_root_alias(request: Request):
    """Redirect finance root to gastos module."""
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/finance")
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/admin/gastos/expenses{query}", status_code=307)


@app.get("/finance/expenses", include_in_schema=False)
@app.get("/finance/expenses/", include_in_schema=False)
async def finance_expenses_alias(request: Request):
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/finance/expenses")
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/admin/gastos/expenses{query}", status_code=307)


@app.get("/finance/my-expenses", include_in_schema=False)
@app.get("/finance/my-expenses/", include_in_schema=False)
async def finance_my_expenses_alias(request: Request):
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/finance/my-expenses")
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/gastos/mis-gastos{query}", status_code=307)


@app.get("/finance/accounts", include_in_schema=False)
@app.get("/finance/accounts/", include_in_schema=False)
async def finance_accounts_alias(request: Request):
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/finance/accounts")
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/admin/cuentas-contables{query}", status_code=307)


@app.get("/finance/unmapped", include_in_schema=False)
@app.get("/finance/unmapped/", include_in_schema=False)
async def finance_unmapped_alias(request: Request):
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/finance/unmapped")
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/admin/gastos/sin-cuenta-contable{query}", status_code=307)


@app.get("/telmex", include_in_schema=False)
@app.get("/telmex/", include_in_schema=False)
@app.get("/telmex/{path:path}", include_in_schema=False)
async def copa_telmex_spa(path: str = ""):
    if copa_telmex_dist_dir is None or not copa_telmex_dist_dir.exists():
        raise HTTPException(status_code=404, detail="Copa Telmex frontend not deployed")
    target = _resolve_spa_file(copa_telmex_dist_dir, path)
    headers = {}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-store"
    elif target.suffix.lower() in _SPA_ASSET_EXTENSIONS or "assets" in target.parts:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


@app.on_event("startup")
async def startup_event():
    """Startup event - test database connection and create tables"""
    batch_enabled = os.getenv("CTT_BATCH_REVIEW_ENABLED", "0")
    if batch_enabled not in {"0", "1"}:
        raise ValueError("CTT_BATCH_REVIEW_ENABLED must be 0 or 1")
    configure_batch_review_client(
        app,
        StaffReviewClientSettings(
            enabled=batch_enabled == "1",
            base_url=os.getenv("CTT_BATCH_REVIEW_URL", ""),
            key_path=(
                Path(os.environ["CTT_BATCH_REVIEW_KEY_PATH"])
                if batch_enabled == "1" and os.getenv("CTT_BATCH_REVIEW_KEY_PATH")
                else None
            ),
        ),
    )
    enabled = os.getenv("CTT_STAFF_REVIEW_ENABLED", "0")
    if enabled not in {"0", "1"}:
        raise ValueError("CTT_STAFF_REVIEW_ENABLED must be 0 or 1")
    configure_staff_review_client(
        app,
        StaffReviewClientSettings(
            enabled=enabled == "1",
            base_url=os.getenv("CTT_STAFF_REVIEW_URL", ""),
            key_path=(
                Path(os.environ["CTT_STAFF_REVIEW_KEY_PATH"])
                if enabled == "1" and os.getenv("CTT_STAFF_REVIEW_KEY_PATH")
                else None
            ),
        ),
    )
    try:
        # Create all tables (including CFDIReport)
        async with db_engine.begin() as conn:
            from devnous.gastos.amex_schema_policy import runtime_managed_tables

            await conn.run_sync(
                Base.metadata.create_all,
                tables=runtime_managed_tables(Base.metadata),
            )
            guard_report = await apply_schema_guard(conn, logger=logger, strict=False)
            health_report = await check_schema_health(conn)
        logger.info("✅ Database tables created/verified")
        if guard_report.get("failed_count"):
            logger.warning("⚠️ Schema guard had failures: %s", guard_report.get("failed"))
        if not health_report.get("ok"):
            logger.warning("⚠️ Schema health still has gaps: %s", health_report)

        ensure_batch_staging_root(_batch_staging_root())
        purged_uploads = await _purge_expired_batch_uploads()
        if purged_uploads:
            logger.info(
                "Purged %s expired registration batch upload(s) on startup",
                purged_uploads,
            )

        async with async_session_maker() as session:
            copa_db = CopaTelmexDB(session)
            stats = await copa_db.get_registration_stats()
            logger.info(f"✅ Database connected - {stats['total_teams']} teams, {stats['total_players']} players")

        recovered = await recover_orphaned_sat_jobs()
        if recovered:
            logger.warning("Recovered %s orphaned SAT background job(s) on startup", recovered)
    except Exception as e:
        logger.error(f"❌ Database connection failed: {e}")


@app.on_event("shutdown")
async def shutdown_event():
    """Shutdown event - stop SAT jobs and close database connections"""
    await close_batch_review_client(app)
    await close_staff_review_client(app)
    try:
        await shutdown_background_jobs()
    except Exception as exc:
        logger.error("SAT background shutdown failed: %s", exc)
    await db_engine.dispose()
    logger.info("✅ Database connections closed")


@app.get("/", include_in_schema=False)
async def root_enterprise_home(request: Request):
    """Enterprise home entrypoint with hard auth gate."""
    if not _has_internal_session(request):
        return _redirect_to_login(request, fallback="/assistant")
    if _is_session_empleado_role(request):
        return RedirectResponse(url="/panel", status_code=307)
    if str(request.session.get("rol") or "").strip().lower() in {
        "admin", "finanzas", "superadmin", "super_admin"
    }:
        return RedirectResponse(url="/panel", status_code=307)
    return RedirectResponse(url="/assistant", status_code=307)


@app.get("/healthz", include_in_schema=False)
async def healthz() -> JSONResponse:
    """Shallow liveness check for nginx/systemd monitoring."""
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "status": "healthy",
            "service": "samchat-gastos",
            "app_url": public_app_url,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        },
    )


@app.get("/readyz", include_in_schema=False)
async def readyz() -> JSONResponse:
    """Readiness check covering DB, schema, and private staging storage."""
    try:
        async with db_engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
            schema_health = await check_schema_health(conn)
        try:
            root = _batch_staging_root()
            storage_ok = (
                root.is_dir()
                and not root.is_symlink()
                and os.access(root, os.R_OK | os.W_OK | os.X_OK)
            )
            storage_health = {
                "ok": storage_ok,
                "status": "ready" if storage_ok else "unavailable",
            }
        except BatchUploadStorageError as storage_exc:
            storage_health = {"ok": False, "status": storage_exc.code}
        ok = bool(schema_health.get("ok")) and bool(storage_health.get("ok"))
        status_code = 200 if ok else 503
        status = "healthy" if ok else "degraded"
        return JSONResponse(
            status_code=status_code,
            content={
                "ok": ok,
                "status": status,
                "service": "samchat-gastos",
                "app_url": public_app_url,
                "schema_health": schema_health,
                "batch_staging_health": storage_health,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception as exc:
        logger.exception("Readiness check failed")
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "status": "unhealthy",
                "service": "samchat-gastos",
                "app_url": public_app_url,
                "error": str(exc),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            },
        )


@app.get("/torneos", response_class=HTMLResponse)
async def tournament_selector(request: Request):
    """Tournament selector page (kept as optional route)."""
    return templates.TemplateResponse(
        "tournament_selector.html",
        {
            "request": request,
            "copa_america_frontend_url": copa_america_frontend_url,
            "copa_telmex_frontend_url": copa_telmex_frontend_url,
        },
    )


@app.get("/dashboard", response_class=HTMLResponse)
async def home(request: Request):
    """Dashboard page with statistics"""
    redirect = _ensure_legacy_copa_dashboard_access(request, html_fallback="/dashboard")
    if redirect is not None:
        return redirect
    try:
        async with async_session_maker() as session:
            copa_db = CopaTelmexDB(session)
            stats = await copa_db.get_registration_stats()

            # Get recent registrations
            registrations = await copa_db.get_registrations_needing_review()
            draft_lookup = aliased(RegistrationReviewDraft)
            latest_draft_id = (
                select(draft_lookup.id)
                .where(
                    draft_lookup.session_id == RegistrationReviewSession.id
                )
                .order_by(
                    draft_lookup.draft_version.desc(),
                    draft_lookup.created_at.desc(),
                )
                .limit(1)
                .correlate(RegistrationReviewSession)
                .scalar_subquery()
            )
            review_result = await session.execute(
                select(
                    RegistrationReviewSession.id.label("id"),
                    RegistrationReviewSession.status.label("status"),
                    RegistrationReviewSession.tournament_slug.label(
                        "tournament_slug"
                    ),
                    RegistrationReviewSession.started_at.label("started_at"),
                    RegistrationReviewSession.updated_at.label("updated_at"),
                    RegistrationReviewDraft.updated_at.label("draft_updated_at"),
                    RegistrationReviewDraft.validation["ready_to_commit"]
                    .as_boolean()
                    .label("ready_to_commit"),
                    RegistrationReviewDraft.validation["blocking_issue_count"]
                    .as_integer()
                    .label("blocking_issue_count"),
                    RegistrationReviewDraft.validation["issue_count"]
                    .as_integer()
                    .label("issue_count"),
                    RegistrationReviewDraft.validation["player_count"]
                    .as_integer()
                    .label("player_count"),
                    RegistrationReviewDraft.validation["audit"]["telegram_intake"][
                        "intake_folio"
                    ]
                    .as_string()
                    .label("intake_folio"),
                )
                .outerjoin(
                    RegistrationReviewDraft,
                    RegistrationReviewDraft.id == latest_draft_id,
                )
                .where(RegistrationReviewSession.status != "committed")
            )
            review_records = review_result.mappings().all()
            review_operations = build_home_operations_snapshot(review_records)
            ctt_reports_url = None
            if _has_internal_session(request):
                try:
                    employee = await get_current_empleado(request, session=session)
                    ctt_reports_url = await ctt_reports_url_for_employee(session, employee)
                except HTTPException:
                    pass

            return templates.TemplateResponse(
                "home.html",
                {
                    "request": request,
                    "stats": stats,
                    "pending_reviews": len(registrations),
                    "review_operations": review_operations,
                    "ctt_reports_url": ctt_reports_url,
                },
            )
    except Exception:
        _raise_dashboard_internal_error("Error loading home page")


@app.get("/api/stats", response_class=JSONResponse)
async def get_stats(request: Request):
    """API endpoint for statistics"""
    _ensure_legacy_copa_dashboard_access(request)
    async with async_session_maker() as session:
        copa_db = CopaTelmexDB(session)
        stats = await copa_db.get_registration_stats()
        return stats


async def _read_ctt_roster_team(
    session: AsyncSession,
    employee,
    team: Team,
    *,
    write: bool = False,
) -> bool:
    from devnous.copa_telmex.ctt_report_access import enforce_ctt_roster_access

    return await enforce_ctt_roster_access(
        session,
        employee_id=str(employee.id),
        role=str(employee.rol),
        roster_slug=team.tournament_slug,
        state=team.state,
        write=write,
    )


async def _visible_ctt_roster_teams(
    session: AsyncSession,
    request: Request,
    teams: List[Team],
    *,
    roster_slug: str | None = None,
    state_code: str | None = None,
    managed_slugs: frozenset[str] | None = None,
) -> List[Team]:
    from devnous.copa_telmex.ctt_municipality_catalog import (
        load_ctt_municipality_catalog,
        resolve_ctt_geography,
    )
    from devnous.copa_telmex.ctt_report_access import (
        CTT_ROSTER_SLUG,
        ctt_scope_allows_state,
        list_ctt_report_editions,
        list_managed_ctt_roster_slugs,
    )

    scoped_request = bool(CTT_ROSTER_SLUG.fullmatch(roster_slug or ""))
    if state_code and not scoped_request:
        raise HTTPException(
            422, "Selecciona una edición de CTT para filtrar por estado."
        )
    if state_code and state_code not in load_ctt_municipality_catalog().states:
        raise HTTPException(422, "Selecciona una entidad válida del catálogo INEGI.")
    if not scoped_request and not any(
        CTT_ROSTER_SLUG.fullmatch(getattr(team, "tournament_slug", None) or "")
        for team in teams
    ):
        return teams
    if managed_slugs is None:
        managed_slugs = await list_managed_ctt_roster_slugs(session)
    if scoped_request and roster_slug not in managed_slugs:
        raise HTTPException(503, "El padrón por edición de CTT no está disponible.")
    unmanaged_pending = await _pending_ctt_roster_teams(
        session, [team for team in teams if team.tournament_slug not in managed_slugs]
    )
    teams = [team for team in teams if team.id not in unmanaged_pending]
    ctt_teams = [team for team in teams if team.tournament_slug in managed_slugs]
    if not scoped_request and not ctt_teams:
        return teams
    employee = await get_current_empleado(request, session)
    editions = await list_ctt_report_editions(
        session,
        employee_id=str(employee.id),
        role=str(employee.rol),
        roster_slug=roster_slug,
    )
    by_slug = {edition.roster_slug: edition for edition in editions or []}
    if scoped_request and roster_slug not in by_slug:
        raise HTTPException(403, "La edición está fuera de tu alcance de CTT.")
    if state_code and not ctt_scope_allows_state(by_slug[roster_slug], state_code):
        raise HTTPException(403, "El estado está fuera de tu alcance de CTT.")
    permitted = {
        team.id
        for team in ctt_teams
        if team.tournament_slug in by_slug
        and ctt_scope_allows_state(by_slug[team.tournament_slug], team.state)
        and (
            not state_code
            or resolve_ctt_geography(team.state, None).state_code == state_code
        )
    }
    ctt_ids = {team.id for team in ctt_teams}
    return [team for team in teams if team.id not in ctt_ids or team.id in permitted]


async def _pending_ctt_roster_teams(
    session: AsyncSession, teams: List[Team]
) -> set[UUID]:
    from devnous.copa_telmex.registration_read_model import (
        CAPTURE_ONLY_ROSTER,
        capture_only_read_enabled,
    )

    ids = [team.id for team in teams if team.tournament_slug == CAPTURE_ONLY_ROSTER]
    if not ids or not await capture_only_read_enabled(session, CAPTURE_ONLY_ROSTER):
        return set()
    result = await session.scalars(
        select(Team.id).where(
            Team.id.in_(ids), func.public.ctt_capture_only_pending(Team.id)
        )
    )
    return set(result)


@app.get("/teams", response_class=HTMLResponse)
async def list_teams(
    request: Request, roster_slug: str | None = None, state_code: str | None = None
):
    """List all teams"""
    redirect = _ensure_legacy_copa_dashboard_access(request, html_fallback="/teams")
    if redirect is not None:
        return redirect
    try:
        async with async_session_maker() as session:
            copa_db = CopaTelmexDB(session)

            from sqlalchemy import select
            from devnous.copa_telmex.models import Team

            query = select(Team).order_by(Team.created_at.desc())
            if roster_slug:
                query = query.where(Team.tournament_slug == roster_slug)
            result = await session.execute(query)
            all_teams = await _visible_ctt_roster_teams(
                session,
                request,
                result.scalars().all(),
                roster_slug=roster_slug,
                state_code=state_code,
            )
            pending_teams = await _pending_ctt_roster_teams(session, all_teams)

            # Convert to dict for template
            teams_data = []
            for team in all_teams:
                eligibility_pending = team.id in pending_teams
                if eligibility_pending:
                    player_count = await session.scalar(
                        select(func.count(Player.id)).where(
                            Player.team_id == team.id,
                            Player.governance_state == "PENDING_ELIGIBILITY",
                        )
                    )
                else:
                    player_count = len(await copa_db.get_players_by_team(team.id))
                teams_data.append({
                    "id": str(team.id),
                    "name": team.name,
                    "category": team.category or "N/A",
                    "gender": team.gender or "N/A",
                    "state": team.state or "N/A",
                    "municipality": getattr(team, "municipality", None) or "N/A",
                    "player_count": player_count,
                    "eligibility_pending": eligibility_pending,
                    "created_at": team.created_at.strftime("%Y-%m-%d %H:%M")
                })

            return templates.TemplateResponse(
                "teams.html",
                {
                    "request": request,
                    "teams": teams_data,
                    "roster_slug": roster_slug,
                }
            )
    except HTTPException:
        raise
    except Exception:
        _raise_dashboard_internal_error("Error loading teams")


@app.get("/team/{team_id}", response_class=HTMLResponse)
async def view_team(request: Request, team_id: str):
    """View team details and players"""
    redirect = _ensure_legacy_copa_dashboard_access(request, html_fallback=f"/team/{team_id}")
    if redirect is not None:
        return redirect
    from devnous.copa_telmex.ctt_report_access import CTT_ROSTER_SLUG

    try:
        async with async_session_maker() as session:
            copa_db = CopaTelmexDB(session)

            team = await copa_db.get_team_by_id(UUID(team_id))
            if not team:
                raise HTTPException(status_code=404, detail="Team not found")

            scoped_ctt = False
            eligibility_pending = False
            can_edit = True
            staff_data = []
            external_checks = []
            if CTT_ROSTER_SLUG.fullmatch(team.tournament_slug or ""):
                employee = await get_current_empleado(request, session)
                scoped_ctt = await _read_ctt_roster_team(session, employee, team)
                eligibility_pending = bool(await _pending_ctt_roster_teams(session, [team]))
                if eligibility_pending and not scoped_ctt:
                    raise HTTPException(
                        403, "El expediente está fuera de tu alcance de CTT."
                    )
                if scoped_ctt:
                    from devnous.copa_telmex.ctt_registration_report import (
                        ctt_registration_category,
                    )

                    external_checks.append("RENAPO")
                    if ctt_registration_category(team.category, team.gender) in {
                        "juvenil", "varonil"
                    }:
                        external_checks.append("FMF / Liga MX")
                    can_edit = not eligibility_pending and str(employee.rol).lower() in {
                        "coordinador", "admin", "superadmin", "super_admin"
                    }
                    if can_edit:
                        try:
                            await _read_ctt_roster_team(
                                session, employee, team, write=True
                            )
                        except HTTPException as exc:
                            if exc.status_code != 403:
                                raise
                            can_edit = False
                    staff_governance = (
                        (TeamStaff.governance_state == "PENDING_ELIGIBILITY",)
                        if eligibility_pending
                        else (
                            TeamStaff.governance_state == "ACTIVE",
                            TeamStaff.finality_receipt_id.is_not(None),
                        )
                    )
                    staff = await session.execute(
                        select(
                            TeamStaff.role,
                            TeamStaff.first_name,
                            TeamStaff.last_name,
                            TeamStaff.birth_date,
                            TeamStaff.curp,
                            TeamStaff.photo_path,
                        )
                        .where(
                            TeamStaff.team_id == team.id,
                            *staff_governance,
                        )
                        .order_by(TeamStaff.staff_slot)
                    )
                    staff_data = [
                        {
                            "role": person.role,
                            "name": " ".join(
                                filter(None, (person.first_name, person.last_name))
                            ),
                            "birth_date": person.birth_date,
                            "curp": person.curp,
                            "photo_url": _public_storage_path(person.photo_path),
                        }
                        for person in staff
                    ]

            if eligibility_pending:
                players = await session.scalars(
                    select(Player)
                    .where(
                        Player.team_id == team.id,
                        Player.governance_state == "PENDING_ELIGIBILITY",
                    )
                    .order_by(Player.roster_index, Player.id)
                )
            else:
                players = await copa_db.get_players_by_team(team.id)

            # Convert to dict for template
            team_data = {
                "id": str(team.id),
                "name": team.name,
                "category": team.category or "N/A",
                "gender": team.gender or "N/A",
                "league": team.league or "N/A",
                "league_phone": team.league_phone or "N/A",
                "league_address": team.league_address or "N/A",
                "representative_name": team.representative_name or "N/A",
                "contact_phone": team.contact_phone or "N/A",
                "contact_email": team.contact_email or "N/A",
                "state": team.state or "N/A",
                "municipality": team.municipality or "N/A",
                "roster_image_path": (team.roster_image_path or "").lstrip("/") or None,
                "postcommit_revision": team.postcommit_revision,
                "created_at": team.created_at.strftime("%Y-%m-%d %H:%M")
            }

            players_data = []
            for player in players:
                players_data.append({
                    "id": str(player.id),
                    "full_name": player.full_name,
                    "first_name": player.first_name,
                    "last_name": player.last_name,
                    "birth_date": player.birth_date.strftime("%Y-%m-%d") if player.birth_date else "N/A",
                    "curp": player.curp or "N/A",
                    "email": player.email or "N/A",
                    "photo_url": _public_storage_path(player.photo_path),
                    "ocr_confidence": f"{player.ocr_confidence*100:.0f}%" if player.ocr_confidence else "N/A",
                    "needs_review": player.needs_review,
                    "verified_by_human": player.verified_by_human,
                    "postcommit_revision": player.postcommit_revision,
                    "created_at": player.created_at.strftime("%Y-%m-%d %H:%M")
                })

            return templates.TemplateResponse(
                "team_detail.html",
                {
                    "request": request,
                    "team": team_data,
                    "players": players_data,
                    "staff": staff_data,
                    "external_checks": external_checks,
                    "can_edit": can_edit,
                    "scoped_ctt": scoped_ctt,
                    "eligibility_pending": eligibility_pending,
                    "roster_slug": team.tournament_slug if scoped_ctt else None,
                },
                headers={"Cache-Control": "private, no-store"},
            )
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid team ID")
    except HTTPException:
        raise
    except Exception:
        _raise_dashboard_internal_error("Error loading team")


@app.get("/players", response_class=HTMLResponse)
async def list_players(request: Request, needs_review: Optional[bool] = None):
    """List all players or players needing review"""
    redirect = _ensure_legacy_copa_dashboard_access(request, html_fallback="/players")
    if redirect is not None:
        return redirect
    from devnous.copa_telmex.ctt_report_access import list_managed_ctt_roster_slugs

    try:
        async with async_session_maker() as session:
            query = (
                select(Player, Team)
                .join(Team, Team.id == Player.team_id)
            )
            if needs_review:
                query = query.where(
                    Player.needs_review.is_(True), Player.verified_by_human.is_(False)
                ).order_by(Player.created_at)
            else:
                query = query.order_by(Player.created_at.desc())
            rows = (await session.execute(query)).all()
            teams = {team.id: team for _, team in rows}
            managed_slugs = await list_managed_ctt_roster_slugs(session)
            visible_ids = {
                team.id
                for team in await _visible_ctt_roster_teams(
                    session, request, list(teams.values()), managed_slugs=managed_slugs
                )
            }
            pending_teams = await _pending_ctt_roster_teams(
                session, [teams[team_id] for team_id in visible_ids]
            )

            # Convert to dict for template
            players_data = []
            for player, team in rows:
                if (
                    player.governance_state == "PENDING_ELIGIBILITY"
                    or team.id not in visible_ids
                    or team.id in pending_teams
                    or (
                        team.tournament_slug in managed_slugs
                        and player.governance_state not in {"ACTIVE", "LEGACY_ACTIVE"}
                    )
                ):
                    continue
                players_data.append({
                    "id": str(player.id),
                    "full_name": player.full_name,
                    "team_name": team.name,
                    "team_id": str(player.team_id),
                    "birth_date": player.birth_date.strftime("%Y-%m-%d") if player.birth_date else "N/A",
                    "photo_url": _public_storage_path(player.photo_path),
                    "ocr_confidence": f"{player.ocr_confidence*100:.0f}%" if player.ocr_confidence else "N/A",
                    "needs_review": player.needs_review,
                    "verified_by_human": player.verified_by_human,
                    "created_at": player.created_at.strftime("%Y-%m-%d %H:%M")
                })

            return templates.TemplateResponse(
                "players.html",
                {
                    "request": request,
                    "players": players_data,
                    "filter": "needs_review" if needs_review else "all"
                },
                headers={"Cache-Control": "private, no-store"},
            )
    except HTTPException:
        raise
    except Exception:
        _raise_dashboard_internal_error("Error loading players")


@app.get("/registration-review", response_class=HTMLResponse)
async def list_registration_review_sessions(request: Request):
    """List pre-capture OCR review sessions."""
    redirect = _ensure_registration_review_access(request, html_fallback="/registration-review")
    if redirect is not None:
        return redirect
    try:
        async with async_session_maker() as session:
            result = await session.execute(
                select(RegistrationReviewSession)
                .options(
                    selectinload(RegistrationReviewSession.assets),
                    selectinload(RegistrationReviewSession.drafts),
                )
                .order_by(RegistrationReviewSession.started_at.desc())
                .limit(100)
            )
            sessions = result.scalars().unique().all()

            session_rows = []
            for review_session in sessions:
                draft = review_session.draft
                validation = draft.validation if draft and isinstance(draft.validation, dict) else {}
                first_asset = review_session.assets[0] if review_session.assets else None
                session_rows.append(
                    {
                        "id": str(review_session.id),
                        "status": review_session.status,
                        "provider": review_session.provider,
                        "source": review_session.source,
                        "tournament_slug": review_session.tournament_slug,
                        "started_at": review_session.started_at.strftime("%Y-%m-%d %H:%M"),
                        "issue_count": int(validation.get("issue_count") or 0),
                        "player_count": int(validation.get("player_count") or 0),
                        "needs_review": bool(validation.get("needs_review")),
                        "committed_team_id": str(review_session.committed_team_id) if review_session.committed_team_id else None,
                        "cover_url": (
                            _review_asset_public_url(first_asset)
                            if first_asset
                            else None
                        ),
                    }
                )

            return templates.TemplateResponse(
                "registration_review_list.html",
                {
                    "request": request,
                    "sessions": session_rows,
                },
            )
    except Exception:
        _raise_dashboard_internal_error("Error loading review sessions")


@app.get("/registration-review/new", response_class=HTMLResponse)
async def new_registration_review_session(request: Request):
    """Upload form for a new OCR review session."""
    redirect = _ensure_registration_review_access(request, html_fallback="/registration-review/new")
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(
        "registration_review_new.html",
        {
            "request": request,
            "max_files": REVIEW_SESSION_MAX_FILES,
            "review_provider": review_ocr_provider,
            "tournament_options": _review_tournament_options("copa_telmex"),
        },
    )


@app.post("/api/registration-review")
async def create_registration_review_session(request: Request):
    """Create a new review session from uploaded roster images."""
    _ensure_registration_review_access(request)
    form_data = await request.form()
    uploads = [upload for upload in form_data.getlist("files") if getattr(upload, "filename", None)]
    if not uploads:
        raise _review_error("missing_files", "Sube al menos una imagen.")
    if len(uploads) > REVIEW_SESSION_MAX_FILES:
        raise _review_error(
            "too_many_files",
            f"Solo se permiten hasta {REVIEW_SESSION_MAX_FILES} imágenes por revisión.",
        )

    created_by_user_id = None
    try:
        created_by_user_id = str((request.session or {}).get("empleado_id") or "").strip() or None
    except Exception:
        created_by_user_id = None

    async with async_session_maker() as session:
        review_session = RegistrationReviewSession(
            status="uploaded",
            source="web",
            provider=(form_data.get("provider") or "local").strip() or "local",
            tournament_slug=(form_data.get("tournament_slug") or "").strip() or None,
            created_by_user_id=created_by_user_id,
        )
        session.add(review_session)
        await session.flush()

        stored_assets = await _store_review_uploads(review_session.id, uploads)
        if not stored_assets:
            raise HTTPException(status_code=400, detail="No pude guardar las imágenes de la sesión.")

        initial_assets = []
        for asset_payload in stored_assets:
            asset = RegistrationReviewAsset(
                session_id=review_session.id,
                page_index=asset_payload["page_index"],
                image_path=asset_payload["image_path"],
                sha256=asset_payload["sha256"],
                width=asset_payload["width"],
                height=asset_payload["height"],
            )
            session.add(asset)
            initial_assets.append(asset)

        review_session.status = "processing"
        extraction, raw_payload, detected_provider, layout_regions = await _process_review_assets(stored_assets)
        review_session.provider = detected_provider or review_session.provider
        initial_draft = await _upsert_review_draft(
            session,
            review_session,
            extraction,
            raw_payload,
            layout_regions=layout_regions,
            mutation_type="web_upload_created",
            actor_id=created_by_user_id,
        )
        for asset in initial_assets:
            asset.admitted_draft_id = initial_draft.id
            asset.source_base_draft_id = initial_draft.id
            asset.source_base_content_hash = initial_draft.content_hash
            asset.source_ocr_run_ref = f"initial:{initial_draft.id}"
            asset.admission_operation_id = initial_draft.mutation_operation_id
            asset.admission_decision_id = initial_draft.mutation_decision_id
            asset.admission_receipt_id = initial_draft.mutation_receipt_id
        await session.commit()

    return RedirectResponse(url=f"/registration-review/{review_session.id}", status_code=303)


@app.post("/api/registration-review/batches", response_class=JSONResponse)
async def admit_registration_review_batch(request: Request):
    """Admit exact reviewed dossiers as drafts; never commit teams or eligibility."""
    _ensure_registration_review_access(request)
    actor = _review_session_actor(request)
    actor_id = str(actor.get("user_id") or "").strip()
    if not actor_id:
        raise HTTPException(status_code=401, detail="Sesión inválida para admitir el lote.")
    form_data = await request.form()
    manifest_upload = form_data.get("manifest")
    if not getattr(manifest_upload, "filename", None):
        raise _review_error("manifest_missing", "Adjunta el manifiesto privado del lote.")
    try:
        manifest_bytes = await _read_upload_limited(manifest_upload)
        raw_manifest = json.loads(manifest_bytes.decode("utf-8"))
        manifest = validate_batch_admission_manifest(raw_manifest)
    except (BatchAdmissionError, UnicodeDecodeError, ValueError) as exc:
        code = exc.code if isinstance(exc, BatchAdmissionError) else "MANIFEST_INVALID"
        raise _review_error(code.lower(), "El manifiesto no es válido.") from exc

    uploads = [
        upload
        for upload in form_data.getlist("files")
        if getattr(upload, "filename", None)
    ]
    upload_files: Dict[str, Any] = {}
    for upload in uploads:
        filename = Path(str(upload.filename)).name
        if filename != upload.filename or filename in upload_files:
            raise _review_error(
                "source_file_ambiguous", "Los nombres de PDF deben ser únicos y seguros."
            )
        upload_files[filename] = upload
    expected_files = {item["pdf"] for item in manifest["documents"]}
    if set(upload_files) != expected_files:
        raise _review_error(
            "source_file_set_mismatch", "Adjunta exactamente los PDF del manifiesto."
        )
    for document in manifest["documents"]:
        if await _batch_pdf_digest(upload_files[document["pdf"]]) != document["pdf_sha256"]:
            raise _review_error(
                "source_pdf_hash_mismatch", "Un PDF no coincide con el manifiesto."
            )

    result = await _admit_validated_registration_review_batch(
        manifest=manifest,
        upload_files=upload_files,
        actor_id=actor_id,
    )
    return JSONResponse(result, status_code=200)


async def _lock_registration_batch(session: AsyncSession, batch_id: UUID) -> None:
    """Serialize batch transactions without UPDATE on append-only tables.

    PostgreSQL's two-integer lock namespace is separate from the single-bigint
    upload locks. Hash collisions only serialize otherwise unrelated batches.
    """
    batch_key = int.from_bytes(
        hashlib.sha256(batch_id.bytes).digest()[:4], "big", signed=True
    )
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :batch_key)"),
        {"namespace": 0x43545442, "batch_key": batch_key},
    )


async def _admit_validated_registration_review_batch(
    *,
    manifest: Dict[str, Any],
    upload_files: Dict[str, Any],
    actor_id: str,
    max_new_documents: Optional[int] = None,
) -> Dict[str, Any]:
    """Admit validated sources, optionally advancing one new dossier per call."""

    edition = manifest["edition"]
    async with async_session_maker() as session:
        edition_row = (
            await session.execute(
                text(
                    """SELECT e.id::text AS id FROM copa_telmex_tournament_editions e
                       JOIN tournaments t ON t.id = e.tournament_id
                       WHERE e.tournament_id = CAST(:tournament_id AS uuid)
                         AND e.edition_year = :edition_year
                         AND e.roster_slug = :roster_slug
                         AND e.active = TRUE AND t.active = TRUE"""
                ),
                edition,
            )
        ).mappings().one_or_none()
        if edition_row is None:
            raise _review_error(
                "edition_scope_missing", "La edición activa del manifiesto no existe."
            )
        edition_id = UUID(edition_row["id"])
        batch_id = uuid5(
            NAMESPACE_URL,
            f"ctt-registration-batch:{edition_id}:{manifest['manifest_sha256']}",
        )
        await _lock_registration_batch(session, batch_id)
        documents_by_id = {
            item["document_id"]: item for item in manifest["documents"]
        }
        existing_bindings = (
            (
                await session.execute(
                    select(RegistrationBatchDocument).where(
                        RegistrationBatchDocument.tournament_edition_id == edition_id,
                        RegistrationBatchDocument.document_id.in_(documents_by_id),
                    )
                )
            )
            .scalars()
            .all()
        )
        for existing in existing_bindings:
            expected = documents_by_id[existing.document_id]
            receipt = (
                existing.admission_receipt
                if isinstance(existing.admission_receipt, dict)
                else {}
            )
            if (
                existing.batch_id != batch_id
                or existing.source_filename != expected["pdf"]
                or existing.pdf_sha256 != expected["pdf_sha256"]
                or existing.source_pages_sha256
                != expected["source_pages_sha256"]
                or existing.payload_sha256 != expected["payload_sha256"]
                or receipt.get("manifest_sha256") != manifest["manifest_sha256"]
            ):
                raise _review_error(
                    "document_identity_conflict",
                    "Un expediente existente pertenece a otro lote o evidencia.",
                )
        await session.execute(
            text(
                """INSERT INTO copa_telmex_registration_batches
                   (id, tournament_edition_id, manifest_sha256, document_count,
                    admitted_by_user_id)
                   VALUES (:id, :edition_id, :manifest_sha256, :document_count,
                           :actor_id)
                   ON CONFLICT (id) DO NOTHING"""
            ),
            {
                "id": batch_id,
                "edition_id": edition_id,
                "manifest_sha256": manifest["manifest_sha256"],
                "document_count": len(manifest["documents"]),
                "actor_id": actor_id,
            },
        )
        batch = (
            await session.execute(
                select(RegistrationBatch).where(RegistrationBatch.id == batch_id)
            )
        ).scalar_one()
        if (
            batch.manifest_sha256 != manifest["manifest_sha256"]
            or batch.tournament_edition_id != edition_id
            or batch.document_count != len(manifest["documents"])
        ):
            raise _review_error("batch_identity_conflict", "El lote existente no coincide.")
        await session.commit()

    results = []
    new_documents = 0
    for document in manifest["documents"]:
        if (
            max_new_documents is not None
            and new_documents >= max_new_documents
        ):
            break
        async with async_session_maker() as session:
            await _lock_registration_batch(session, batch_id)
            existing = (
                await session.execute(
                    select(RegistrationBatchDocument).where(
                        RegistrationBatchDocument.tournament_edition_id == edition_id,
                        RegistrationBatchDocument.document_id == document["document_id"],
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                if (
                    existing.batch_id != batch_id
                    or existing.source_filename != document["pdf"]
                    or existing.pdf_sha256 != document["pdf_sha256"]
                    or existing.source_pages_sha256
                    != document["source_pages_sha256"]
                    or existing.payload_sha256 != document["payload_sha256"]
                    or not isinstance(existing.admission_receipt, dict)
                    or existing.admission_receipt.get("manifest_sha256")
                    != manifest["manifest_sha256"]
                ):
                    raise _review_error(
                        "document_identity_conflict",
                        "Un expediente existente tiene evidencia diferente.",
                    )
                results.append(
                    {
                        "document_id": document["document_id"],
                        "status": "RECOVERED",
                        "review_session_id": str(existing.review_session_id),
                    }
                )
                continue

            review_session_id = uuid5(
                NAMESPACE_URL,
                f"ctt-registration-document:{edition_id}:{document['document_id']}",
            )
            review_session = RegistrationReviewSession(
                id=review_session_id,
                status="uploaded",
                source="batch_admission",
                provider="reviewed_manifest",
                tournament_slug=edition["roster_slug"],
                created_by_user_id=actor_id,
                assets=[],
                drafts=[],
            )
            session.add(review_session)
            await session.flush()
            session_assets_dir = review_uploads_dir / str(review_session_id)
            shutil.rmtree(session_assets_dir, ignore_errors=True)
            try:
                stored_assets = _render_pdf_review_asset_pages(
                    session_assets_dir,
                    await _read_batch_pdf(upload_files[document["pdf"]]),
                    pages=document["pages"],
                )
            except BaseException:
                shutil.rmtree(session_assets_dir, ignore_errors=True)
                raise
            try:
                assets = []
                for asset_payload in stored_assets:
                    asset = RegistrationReviewAsset(
                        session_id=review_session_id,
                        page_index=asset_payload["page_index"],
                        image_path=asset_payload["image_path"],
                        sha256=asset_payload["sha256"],
                        width=asset_payload["width"],
                        height=asset_payload["height"],
                        source_ocr_run_ref=(
                            f"batch:{manifest['manifest_sha256']}:"
                            f"source-page:{asset_payload['source_pdf_page']}"
                        ),
                    )
                    session.add(asset)
                    review_session.assets.append(asset)
                    assets.append(asset)
            except BaseException:
                shutil.rmtree(session_assets_dir, ignore_errors=True)
                raise
            try:
                draft = await _upsert_review_draft(
                    session,
                    review_session,
                    document["extraction"],
                    {
                        "provider": "reviewed_manifest",
                        "batch_manifest_sha256": manifest["manifest_sha256"],
                        "document_id": document["document_id"],
                        "pdf_sha256": document["pdf_sha256"],
                        "source_pages": document["pages"],
                        "payload_sha256": document["payload_sha256"],
                        "human_reviewed": False,
                        "canonical_import_ready": False,
                    },
                    layout_regions={
                        "source_pages": document["pages"],
                        "player_page_map": _batch_player_page_map(document),
                        "staff_evidence": [
                            {
                                "staff_entry_id": item["staff_entry_id"],
                                "slot": item["slot"],
                            }
                            for item in document["extraction"]["staff"]
                        ],
                    },
                    mutation_type="batch_manifest_admitted",
                    actor_id=actor_id,
                )
            except BaseException:
                shutil.rmtree(session_assets_dir, ignore_errors=True)
                raise
            try:
                for asset in assets:
                    asset.admitted_draft_id = draft.id
                    asset.source_base_draft_id = draft.id
                    asset.source_base_content_hash = draft.content_hash
                    asset.admission_operation_id = draft.mutation_operation_id
                    asset.admission_decision_id = draft.mutation_decision_id
                    asset.admission_receipt_id = draft.mutation_receipt_id
                receipt = build_batch_admission_receipt(
                    manifest_sha256=manifest["manifest_sha256"],
                    document=document,
                    actor_id=actor_id,
                    review_session_id=str(review_session_id),
                )
                session.add(
                    RegistrationBatchDocument(
                        id=uuid5(
                            NAMESPACE_URL,
                            "ctt-registration-binding:"
                            f"{edition_id}:{document['document_id']}",
                        ),
                        batch_id=batch_id,
                        tournament_edition_id=edition_id,
                        document_id=document["document_id"],
                        source_filename=document["pdf"],
                        pdf_sha256=document["pdf_sha256"],
                        source_pages=document["pages"],
                        source_pages_sha256=document["source_pages_sha256"],
                        payload_sha256=document["payload_sha256"],
                        review_session_id=review_session_id,
                        admission_receipt=receipt,
                    )
                )
                await session.commit()
            except BaseException:
                shutil.rmtree(session_assets_dir, ignore_errors=True)
                raise
            results.append(
                {
                    "document_id": document["document_id"],
                    "status": "ADMITTED_FOR_REVIEW",
                    "review_session_id": str(review_session_id),
                }
            )
            new_documents += 1
    return {
        "batch_id": str(batch_id),
        "manifest_sha256": manifest["manifest_sha256"],
        "documents": results,
        "committed_teams": 0,
        "grants_eligibility": False,
    }


def _batch_upload_storage_error(exc: BatchUploadStorageError) -> HTTPException:
    return _review_error(exc.code, str(exc))


async def _batch_upload_for_actor(
    session: AsyncSession,
    *,
    upload_id: UUID,
    actor_id: str,
    lock: bool = False,
) -> RegistrationBatchUpload:
    statement = (
        select(RegistrationBatchUpload)
        .options(selectinload(RegistrationBatchUpload.files))
        .where(
            RegistrationBatchUpload.id == upload_id,
            RegistrationBatchUpload.created_by_user_id == actor_id,
        )
    )
    if lock:
        statement = statement.with_for_update()
    upload = (await session.execute(statement)).scalar_one_or_none()
    if upload is None:
        raise _review_error(
            "batch_upload_not_found",
            "La carga temporal no existe o pertenece a otra sesión.",
            status_code=404,
        )
    expires_at = upload.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc) and upload.status not in {
        "admitted",
        "cancelled",
    }:
        try:
            purge_staged_batch_upload(_batch_staging_root(), upload.id)
        except (BatchUploadStorageError, OSError):
            upload.status = "expired"
            logger.warning(
                "Could not purge accessed expired staged batch upload %s",
                upload.id,
            )
        else:
            await session.delete(upload)
        await session.commit()
        raise _review_error(
            "batch_upload_expired",
            "La carga temporal venció. Inicia una carga nueva.",
            status_code=410,
        )
    return upload


async def _batch_upload_status_payload(
    session: AsyncSession, upload: RegistrationBatchUpload
) -> Dict[str, Any]:
    uploaded_files = sum(
        1 for item in upload.files if item.status in {"uploaded", "purged"}
    )
    admitted_documents = 0
    if upload.batch_id is not None:
        admitted_documents = int(
            await session.scalar(
                select(func.count(RegistrationBatchDocument.id)).where(
                    RegistrationBatchDocument.batch_id == upload.batch_id
                )
            )
            or 0
        )
    return {
        "ok": True,
        "upload_id": str(upload.id),
        "status": upload.status,
        "expected_files": upload.file_count,
        "uploaded_files": uploaded_files,
        "expected_documents": upload.document_count,
        "admitted_documents": admitted_documents,
        "expires_at": upload.expires_at.isoformat(),
        "files": [
            {
                "name": item.source_filename,
                "status": item.status,
                "byte_count": item.byte_count,
            }
            for item in upload.files
        ],
        "committed_teams": 0,
        "grants_eligibility": False,
    }


async def _purge_expired_batch_uploads() -> int:
    now = datetime.utcnow()
    async with async_session_maker() as session:
        rows = (
            (
                await session.execute(
                    select(RegistrationBatchUpload).where(
                        RegistrationBatchUpload.expires_at <= now,
                        RegistrationBatchUpload.status.notin_(
                            ("admitted", "cancelled")
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        purged_count = 0
        for upload in rows:
            try:
                purge_staged_batch_upload(_batch_staging_root(), upload.id)
            except (BatchUploadStorageError, OSError):
                upload.status = "expired"
                logger.warning(
                    "Could not purge expired staged batch upload %s", upload.id
                )
                continue
            await session.delete(upload)
            purged_count += 1
        if rows:
            await session.commit()
        return purged_count


def _expected_batch_upload_files(manifest: Dict[str, Any]) -> Dict[str, str]:
    """Return one immutable digest per source filename."""
    expected_files: Dict[str, str] = {}
    for document in manifest["documents"]:
        filename = document["pdf"]
        digest = document["pdf_sha256"]
        previous = expected_files.get(filename)
        if previous is not None and previous != digest:
            raise _review_error(
                "source_file_hash_conflict",
                "Un mismo PDF aparece con hashes distintos en el manifiesto.",
            )
        expected_files[filename] = digest
    return expected_files


@app.post("/api/registration-review/batch-uploads", response_class=JSONResponse)
async def create_registration_batch_upload(request: Request):
    """Validate one manifest and initialize resumable private PDF staging."""
    _ensure_registration_review_access(request)
    actor = _review_session_actor(request)
    actor_id = str(actor.get("user_id") or "").strip()
    if not actor_id:
        raise HTTPException(
            status_code=401,
            detail="Sesión inválida para cargar el lote.",
        )
    form_data = await request.form()
    manifest_upload = form_data.get("manifest")
    if not getattr(manifest_upload, "filename", None):
        raise _review_error(
            "manifest_missing",
            "Selecciona el manifiesto privado del lote.",
        )
    try:
        manifest_bytes = await _read_upload_limited(manifest_upload)
        manifest = validate_batch_admission_manifest(
            json.loads(manifest_bytes.decode("utf-8"))
        )
    except (BatchAdmissionError, UnicodeDecodeError, ValueError) as exc:
        code = exc.code if isinstance(exc, BatchAdmissionError) else "MANIFEST_INVALID"
        raise _review_error(code.lower(), "El manifiesto no es válido.") from exc

    await _purge_expired_batch_uploads()
    edition = manifest["edition"]
    async with async_session_maker() as session:
        edition_row = (
            await session.execute(
                text(
                    """SELECT e.id::text AS id FROM copa_telmex_tournament_editions e
                       JOIN tournaments t ON t.id = e.tournament_id
                       WHERE e.tournament_id = CAST(:tournament_id AS uuid)
                         AND e.edition_year = :edition_year
                         AND e.roster_slug = :roster_slug
                         AND e.active = TRUE AND t.active = TRUE"""
                ),
                edition,
            )
        ).mappings().one_or_none()
        if edition_row is None:
            raise _review_error(
                "edition_scope_missing", "La edición activa del manifiesto no existe."
            )
        edition_id = UUID(edition_row["id"])
        upload_id = uuid5(
            NAMESPACE_URL,
            "ctt-registration-upload:"
            f"{edition_id}:{actor_id}:{manifest['manifest_sha256']}",
        )
        upload = (
            (
                await session.execute(
                    select(RegistrationBatchUpload)
                    .options(selectinload(RegistrationBatchUpload.files))
                    .where(RegistrationBatchUpload.id == upload_id)
                )
            )
            .scalar_one_or_none()
        )
        expected_files = _expected_batch_upload_files(manifest)
        if upload is None:
            upload = RegistrationBatchUpload(
                id=upload_id,
                tournament_edition_id=edition_id,
                manifest_sha256=manifest["manifest_sha256"],
                document_count=len(manifest["documents"]),
                file_count=len(expected_files),
                status="staging",
                created_by_user_id=actor_id,
                expires_at=datetime.utcnow()
                + timedelta(hours=_batch_upload_ttl_hours()),
            )
            upload.files = [
                RegistrationBatchUploadFile(
                    id=uuid5(
                        NAMESPACE_URL,
                        f"ctt-registration-upload-file:{upload_id}:{name}:{digest}",
                    ),
                    source_filename=name,
                    expected_sha256=digest,
                    status="pending",
                )
                for name, digest in sorted(expected_files.items())
            ]
            session.add(upload)
        elif (
            upload.created_by_user_id != actor_id
            or upload.tournament_edition_id != edition_id
            or upload.manifest_sha256 != manifest["manifest_sha256"]
            or upload.document_count != len(manifest["documents"])
            or upload.file_count != len(expected_files)
            or {item.source_filename: item.expected_sha256 for item in upload.files}
            != expected_files
        ):
            raise _review_error(
                "batch_upload_identity_conflict",
                "La carga existente no coincide con el manifiesto.",
                status_code=409,
            )
        if upload.status != "admitted":
            try:
                ensure_batch_staging_root(_batch_staging_root())
                initialize_upload_directory(
                    _batch_staging_root(), upload_id, manifest
                )
            except BatchUploadStorageError as exc:
                raise _batch_upload_storage_error(exc) from exc
        await session.commit()
        return JSONResponse(
            await _batch_upload_status_payload(session, upload), status_code=200
        )


@app.get(
    "/api/registration-review/batch-uploads/{upload_id}",
    response_class=JSONResponse,
)
async def registration_batch_upload_status(upload_id: UUID, request: Request):
    """Return bounded, actor-scoped progress for one staged batch."""
    _ensure_registration_review_access(request)
    actor_id = str(_review_session_actor(request).get("user_id") or "").strip()
    async with async_session_maker() as session:
        upload = await _batch_upload_for_actor(
            session, upload_id=upload_id, actor_id=actor_id
        )
        return JSONResponse(await _batch_upload_status_payload(session, upload))


@app.post(
    "/api/registration-review/batch-uploads/{upload_id}/files",
    response_class=JSONResponse,
)
async def upload_registration_batch_file(upload_id: UUID, request: Request):
    """Stream and verify one expected source PDF below the proxy body limit."""
    _ensure_registration_review_access(request)
    actor_id = str(_review_session_actor(request).get("user_id") or "").strip()
    form_data = await request.form()
    source_upload = form_data.get("file")
    filename = str(getattr(source_upload, "filename", "") or "")
    if not filename:
        raise _review_error("source_file_missing", "Selecciona un PDF del manifiesto.")
    if Path(filename).name != filename or Path(filename).suffix.lower() != ".pdf":
        raise _review_error(
            "source_file_ambiguous",
            "Selecciona un PDF con nombre válido.",
        )
    content_type = str(getattr(source_upload, "content_type", "") or "").lower()
    if content_type and content_type != "application/pdf":
        raise _review_error(
            "invalid_file_type",
            "El archivo seleccionado no es un PDF válido.",
        )
    async with async_session_maker() as session:
        upload = await _batch_upload_for_actor(
            session, upload_id=upload_id, actor_id=actor_id, lock=True
        )
        if upload.status in {"admitted", "cancelled", "expired"}:
            raise _review_error(
                "batch_upload_closed",
                "Esta carga ya no admite archivos.",
                status_code=409,
            )
        expected = next(
            (item for item in upload.files if item.source_filename == filename), None
        )
        if expected is None:
            raise _review_error(
                "source_file_set_mismatch",
                "Selecciona exactamente los PDF indicados por el manifiesto.",
            )
        try:
            path, byte_count = await store_staged_batch_pdf(
                root=_batch_staging_root(),
                upload_id=upload_id,
                upload=source_upload,
                expected_sha256=expected.expected_sha256,
            )
        except BatchUploadStorageError as exc:
            raise _batch_upload_storage_error(exc) from exc
        expected.stored_sha256 = expected.expected_sha256
        expected.byte_count = byte_count
        expected.storage_key = path.name
        expected.status = "uploaded"
        expected.uploaded_at = datetime.utcnow()
        uploaded_files = sum(1 for item in upload.files if item.status == "uploaded")
        upload.status = "ready" if uploaded_files == upload.file_count else "staging"
        upload.expires_at = datetime.utcnow() + timedelta(
            hours=_batch_upload_ttl_hours()
        )
        await session.commit()
        return JSONResponse(await _batch_upload_status_payload(session, upload))


@app.post(
    "/api/registration-review/batch-uploads/{upload_id}/admit-next",
    response_class=JSONResponse,
)
async def admit_next_registration_batch_document(upload_id: UUID, request: Request):
    """Admit at most one new dossier so progress is resumable and observable."""
    _ensure_registration_review_access(request)
    actor_id = str(_review_session_actor(request).get("user_id") or "").strip()
    advisory_key = upload_id.int & ((1 << 63) - 1)
    async with async_session_maker() as lock_session:
        locked = bool(
            await lock_session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
                {"lock_key": advisory_key},
            )
        )
        if not locked:
            raise _review_error(
                "batch_admission_in_progress",
                "El lote ya está avanzando en otra solicitud.",
                status_code=409,
            )
        readers: Dict[str, StagedUploadFile] = {}
        try:
            upload = await _batch_upload_for_actor(
                lock_session, upload_id=upload_id, actor_id=actor_id, lock=True
            )
            if any(item.status != "uploaded" for item in upload.files):
                raise _review_error(
                    "batch_upload_incomplete",
                    "Completa los PDF pendientes antes de admitir expedientes.",
                    status_code=409,
                )
            try:
                manifest = load_staged_batch_manifest(
                    _batch_staging_root(), upload_id
                )
                if manifest["manifest_sha256"] != upload.manifest_sha256:
                    raise BatchUploadStorageError(
                        "batch_manifest_mismatch",
                        "El manifiesto temporal no coincide con la carga.",
                    )
                admitted_document_ids = set(
                    (
                        await lock_session.execute(
                            select(RegistrationBatchDocument.document_id).where(
                                RegistrationBatchDocument.tournament_edition_id
                                == upload.tournament_edition_id,
                                RegistrationBatchDocument.document_id.in_(
                                    document["document_id"]
                                    for document in manifest["documents"]
                                ),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                next_document = next(
                    (
                        document
                        for document in manifest["documents"]
                        if document["document_id"] not in admitted_document_ids
                    ),
                    None,
                )
                required_filenames = (
                    {next_document["pdf"]} if next_document is not None else set()
                )
                required_files = [
                    item
                    for item in upload.files
                    if item.source_filename in required_filenames
                ]
                for item in required_files:
                    path = staged_pdf_path(
                        _batch_staging_root(), upload_id, item.expected_sha256
                    )
                    readers[item.source_filename] = StagedUploadFile(
                        path, item.source_filename
                    )
                for item in required_files:
                    if (
                        await _batch_pdf_digest(readers[item.source_filename])
                        != item.expected_sha256
                    ):
                        raise BatchUploadStorageError(
                            "source_pdf_hash_mismatch",
                            "Un PDF temporal no coincide con el manifiesto.",
                        )
            except BatchUploadStorageError as exc:
                raise _batch_upload_storage_error(exc) from exc
            result = await _admit_validated_registration_review_batch(
                manifest=manifest,
                upload_files=readers,
                actor_id=actor_id,
                max_new_documents=1,
            )
            upload.batch_id = UUID(result["batch_id"])
            admitted_documents = int(
                await lock_session.scalar(
                    select(func.count(RegistrationBatchDocument.id)).where(
                        RegistrationBatchDocument.batch_id == upload.batch_id
                    )
                )
                or 0
            )
            complete = admitted_documents == upload.document_count
            upload.status = "admitted" if complete else "ready"
            upload.expires_at = datetime.utcnow() + timedelta(
                hours=_batch_upload_ttl_hours()
            )
            await lock_session.commit()
            if complete:
                purge_staged_batch_upload(_batch_staging_root(), upload_id)
                async with async_session_maker() as cleanup_session:
                    cleanup_upload = await _batch_upload_for_actor(
                        cleanup_session,
                        upload_id=upload_id,
                        actor_id=actor_id,
                        lock=True,
                    )
                    for item in cleanup_upload.files:
                        item.status = "purged"
                        item.storage_key = None
                    await cleanup_session.commit()
            return JSONResponse(
                {
                    "ok": True,
                    "upload_id": str(upload_id),
                    "status": "admitted" if complete else "ready",
                    "expected_files": upload.file_count,
                    "uploaded_files": upload.file_count,
                    "expected_documents": upload.document_count,
                    "admitted_documents": admitted_documents,
                    "committed_teams": 0,
                    "grants_eligibility": False,
                }
            )
        finally:
            for reader in readers.values():
                await reader.close()


@app.delete(
    "/api/registration-review/batch-uploads/{upload_id}",
    response_class=JSONResponse,
)
async def cancel_registration_batch_upload(upload_id: UUID, request: Request):
    """Cancel staging only while no dossier has been admitted."""
    _ensure_registration_review_access(request)
    actor_id = str(_review_session_actor(request).get("user_id") or "").strip()
    async with async_session_maker() as session:
        upload = await _batch_upload_for_actor(
            session, upload_id=upload_id, actor_id=actor_id, lock=True
        )
        admitted_documents = 0
        if upload.batch_id is not None:
            admitted_documents = int(
                await session.scalar(
                    select(func.count(RegistrationBatchDocument.id)).where(
                        RegistrationBatchDocument.batch_id == upload.batch_id
                    )
                )
                or 0
            )
        if admitted_documents:
            raise _review_error(
                "batch_upload_has_admissions",
                "El lote ya contiene expedientes; reanuda la admisión "
                "en lugar de cancelarla.",
                status_code=409,
            )
        purge_staged_batch_upload(_batch_staging_root(), upload_id)
        await session.execute(
            delete(RegistrationBatchUpload).where(
                RegistrationBatchUpload.id == upload_id
            )
        )
        await session.commit()
        return JSONResponse({"ok": True, "status": "cancelled"})


@app.get("/api/registration-review/{session_id}", response_class=JSONResponse)
async def get_registration_review_session_payload(session_id: str, request: Request):
    """Return raw draft payload for a review session."""
    _ensure_registration_review_access(request)
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid review session ID") from exc

    async with async_session_maker() as session:
        result = await session.execute(
            select(RegistrationReviewSession)
            .options(
                selectinload(RegistrationReviewSession.assets),
                selectinload(RegistrationReviewSession.drafts),
            )
            .where(RegistrationReviewSession.id == session_uuid)
        )
        review_session = result.scalar_one_or_none()
        if not review_session:
            raise HTTPException(status_code=404, detail="Review session not found")

        draft = review_session.draft
        extraction = _get_review_extraction(draft)
        validation = (
            draft.validation
            if draft and isinstance(draft.validation, dict)
            else _build_review_validation(extraction, raw_payload=draft.ocr_raw if draft else None)
        )
        validation = _build_review_commit_validation(
            extraction,
            validation,
            review_session=review_session,
        )

        return {
            "session": {
                "id": str(review_session.id),
                "status": review_session.status,
                "provider": review_session.provider,
                "source": review_session.source,
                "started_at": review_session.started_at.isoformat() if review_session.started_at else None,
                "committed_team_id": str(review_session.committed_team_id) if review_session.committed_team_id else None,
            },
            "assets": [_session_asset_payload(asset) for asset in review_session.assets],
            "draft": {
                "extraction": extraction,
                "validation": validation,
                "layout_regions": draft.layout_regions if draft else None,
                "ocr_raw": draft.ocr_raw if draft else None,
            },
        }


@app.get("/registration-review/{session_id}", response_class=HTMLResponse)
async def view_registration_review_session(request: Request, session_id: str):
    """Workspace to review OCR before committing to the main tables."""
    redirect = _ensure_registration_review_access(
        request, html_fallback=f"/registration-review/{session_id}"
    )
    if redirect is not None:
        return redirect
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid review session ID") from exc

    async with async_session_maker() as session:
        result = await session.execute(
            select(RegistrationReviewSession)
            .options(
                selectinload(RegistrationReviewSession.assets),
                selectinload(RegistrationReviewSession.drafts),
            )
            .where(RegistrationReviewSession.id == session_uuid)
        )
        review_session = result.scalar_one_or_none()
        if not review_session:
            raise HTTPException(status_code=404, detail="Review session not found")

        draft = review_session.draft
        extraction = _get_review_extraction(draft)
        canonical_run = None
        if draft is not None:
            canonical_run_result = await session.execute(
                select(RegistrationOcrRun)
                .join(RegistrationOcrRun.decision)
                .options(
                    selectinload(RegistrationOcrRun.field_diffs),
                    selectinload(RegistrationOcrRun.decision),
                )
                .where(
                    RegistrationOcrRun.base_draft_id == draft.id,
                    RegistrationOcrReprocessDecision.successor_draft_id.is_(
                        None
                    ),
                    RegistrationOcrReprocessDecision.decision.in_(
                        (
                            "REQUIRE_FIELD_REVIEW",
                            "REQUIRE_ROSTER_REVIEW",
                            "DENY_REPROCESS_SUCCESSOR",
                        )
                    ),
                )
                .order_by(RegistrationOcrRun.created_at.desc())
                .limit(1)
            )
            canonical_run = canonical_run_result.scalar_one_or_none()
        canonical_review = build_canonical_review_view(
            (
                canonical_run.proposed_ocr_raw
                if canonical_run is not None
                else draft.ocr_raw if draft else None
            ),
            extraction,
            canonical_run.field_diffs if canonical_run is not None else None,
            canonical_run.decision if canonical_run is not None else None,
        )
        validation = (
            draft.validation
            if draft and isinstance(draft.validation, dict)
            else _build_review_validation(extraction)
        )
        validation = _build_review_commit_validation(
            extraction,
            validation,
            review_session=review_session,
        )
        if canonical_run is not None:
            validation = _attach_unresolved_reprocess_blocker(validation)
        layout_regions = draft.layout_regions if draft and isinstance(draft.layout_regions, dict) else {"pages": {}, "player_page_map": {}}
        player_page_map = layout_regions.get("player_page_map") if isinstance(layout_regions, dict) else {}
        player_rows_map = {
            int(item.get("index") or 0): item for item in (validation.get("player_rows") or [])
        }
        batch_photo_source = review_session.source == "batch_admission"
        display_photo_players = list(extraction.get("players") or [])
        if batch_photo_source:
            display_photo_players = _batch_photo_players(display_photo_players, draft)
        photo_previews = _build_review_player_photo_previews(
            session_id=review_session.id,
            players_payload=display_photo_players,
            assets=list(review_session.assets or []),
            layout_regions=layout_regions,
            batch_source=batch_photo_source,
        )
        players = []
        for idx, player in enumerate(extraction.get("players") or [], 1):
            review_meta = player_rows_map.get(idx) or {}
            players.append(
                {
                    "index": idx,
                    "name": player.get("name") or "",
                    "birth_date": player.get("birth_date") or "",
                    "curp": player.get("curp") or "",
                    "confidence_pct": f"{float(player.get('confidence') or 0.0) * 100:.0f}%",
                    "needs_review": bool(player.get("needs_review")),
                    "issues": review_meta.get("issues") or [],
                    "source_page": int(player_page_map.get(str(idx)) or 1),
                    "has_photo_region": isinstance(player.get("photo_region"), dict),
                    "photo_preview_url": (photo_previews.get(idx) or {}).get("preview_url"),
                    "photo_preview_mode": (photo_previews.get(idx) or {}).get("preview_mode"),
                    "photo_preview_status": (photo_previews.get(idx) or {}).get(
                        "preview_status"
                    ),
                }
            )

        assets = [_session_asset_payload(asset) for asset in review_session.assets]
        protected_staff_context = {}
        if extraction.get("staff"):
            protected_staff_context = await _protected_staff_review_context(
                request, str(session_uuid)
            )
        return templates.TemplateResponse(
            "registration_review_detail.html",
            {
                "request": request,
                **protected_staff_context,
                "review_session": review_session,
                "assets": assets,
                "team": extraction.get("team") or {},
                "manager": extraction.get("manager") or {},
                "staff": extraction.get("staff") or [],
                "players": players,
                "notes": extraction.get("notes") or "",
                "validation": validation,
                "layout_regions": layout_regions,
                "overall_confidence": f"{float(extraction.get('overall_confidence') or 0.0) * 100:.0f}%",
                "canonical_review": canonical_review,
                "canonical_promotion_enabled": _canonical_promotion_enabled(),
                "tournament_options": _review_tournament_options(review_session.tournament_slug or "copa_telmex"),
                "reprocess_request_id": str(uuid4()),
                "page_append_request_id": str(uuid4()),
                "edit_request_id": str(uuid4()),
            },
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )


@app.post("/api/registration-review/{session_id}/edit")
async def edit_registration_review_session(session_id: str, request: Request):
    """Adjudicate and atomically consume exact human field approvals."""
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json":
        # The private writer needs its own locks. Never hold an application
        # write transaction while awaiting the protected proposal service.
        return await _staff_review_routes.prepare_request(request, session_id)
    _ensure_registration_review_access(request)
    actor = _review_session_actor(request)
    if not actor.get("user_id"):
        raise HTTPException(status_code=401, detail="Sesión inválida para editar el draft.")
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid review session ID") from exc

    form_data = await request.form()
    try:
        edit_request_id = UUID(str(form_data.get("edit_request_id") or ""))
    except ValueError as exc:
        raise _review_error(
            "human_edit_request_id_invalid",
            "Recarga la revisión antes de autorizar correcciones.",
            status_code=409,
        ) from exc
    try:
        submitted_version = int(form_data.get("draft_version") or 0)
    except (TypeError, ValueError) as exc:
        raise _review_error(
            "human_edit_base_version_invalid",
            "Recarga la revisión antes de autorizar correcciones.",
            status_code=409,
        ) from exc
    submitted_hash = str(form_data.get("draft_content_hash") or "").strip()
    tenant_id = os.getenv("ZAUBERN_TENANT_ID", "samchat-prod")

    proposal = None
    base_draft = None
    review_session_snapshot = None
    existing_gate_response = None
    async with async_session_maker() as session:
        actor = await _refresh_review_actor(session, actor)
        prior_result = await session.execute(
            select(RegistrationHumanFieldEditProposal)
            .options(
                selectinload(RegistrationHumanFieldEditProposal.approvals),
                selectinload(RegistrationHumanFieldEditProposal.decision),
                selectinload(RegistrationHumanFieldEditProposal.execution),
            )
            .where(
                RegistrationHumanFieldEditProposal.edit_request_id
                == edit_request_id
            )
        )
        proposal = prior_result.scalar_one_or_none()
        result = await session.execute(
            select(RegistrationReviewSession)
            .options(
                selectinload(RegistrationReviewSession.assets),
                selectinload(RegistrationReviewSession.drafts),
            )
            .where(RegistrationReviewSession.id == session_uuid)
        )
        review_session = result.scalar_one_or_none()
        if not review_session or not review_session.draft:
            raise HTTPException(status_code=404, detail="Review draft not found")
        _ensure_review_session_mutable(review_session)
        if proposal is not None:
            if proposal.session_id != review_session.id:
                raise _review_error(
                    "human_edit_request_scope_mismatch",
                    "La autorización pertenece a otro expediente.",
                    status_code=409,
                )
            if proposal.execution is not None:
                return RedirectResponse(
                    url=f"/registration-review/{session_id}", status_code=303
                )
            base_draft = next(
                (
                    draft
                    for draft in review_session.drafts
                    if draft.id == proposal.base_draft_id
                ),
                None,
            )
            if base_draft is None:
                raise _review_error(
                    "human_edit_base_missing",
                    "No existe el draft base de esta autorización.",
                    status_code=409,
                )
            if proposal.decision is not None:
                existing_gate_response = {
                    "successor_authorized": (
                        proposal.decision.decision
                        == "AUTHORIZE_FIELD_EDIT_SUCCESSOR"
                    ),
                    "human_field_edit_decision": dict(
                        proposal.decision.decision_document
                    ),
                    "human_field_edit_receipt": dict(
                        proposal.decision.receipt_document
                    ),
                }
        else:
            base_draft = review_session.draft
            if (
                submitted_version != int(base_draft.draft_version)
                or submitted_hash != base_draft.content_hash
            ):
                raise _review_error(
                    "STALE_HUMAN_APPROVAL",
                    "El draft cambió. Recarga antes de autorizar correcciones.",
                    status_code=409,
                )
            submitted_tournament = str(
                form_data.get("tournament_slug") or ""
            ).strip()
            if submitted_tournament != str(
                review_session.tournament_slug or ""
            ).strip():
                raise _review_error(
                    "FIELD_PATH_NOT_EDITABLE",
                    "El torneo no puede cambiarse mediante una aprobación de campos.",
                    status_code=409,
                )
            base_extraction = ensure_roster_entry_ids(
                _get_review_extraction(base_draft), review_session.id
            )
            edited_extraction = ensure_roster_entry_ids(
                _apply_review_form_edits(form_data, base_extraction),
                review_session.id,
            )
            _, changed_at_iso = _review_event_timestamp()
            corrections = _build_field_corrections(
                base_extraction,
                edited_extraction,
                actor=actor,
                changed_at=changed_at_iso,
            )
            existing_audit = _review_audit_state(
                base_draft.validation
                if isinstance(base_draft.validation, dict)
                else None
            )
            validation = _build_review_commit_validation(
                edited_extraction,
                _build_review_validation(
                    edited_extraction,
                    raw_payload=(
                        base_draft.ocr_raw
                        if isinstance(base_draft.ocr_raw, dict)
                        else None
                    ),
                ),
                review_session=review_session,
            )
            existing_audit["extraction_metadata"] = (
                existing_audit.get("extraction_metadata")
                or _build_review_extraction_metadata(
                    (
                        base_draft.ocr_raw
                        if isinstance(base_draft.ocr_raw, dict)
                        else None
                    ),
                    edited_extraction,
                    review_session=review_session,
                    assets=list(review_session.assets or []),
                )
            )
            if corrections:
                existing_audit["field_corrections"] = list(
                    existing_audit.get("field_corrections") or []
                ) + corrections
                existing_audit["edit_events"] = list(
                    existing_audit.get("edit_events") or []
                ) + [
                    {
                        "changed_by": actor.get("user_id"),
                        "changed_role": actor.get("role"),
                        "changed_at": changed_at_iso,
                        "field_corrections_count": len(corrections),
                        "authority": "REG-S05",
                    }
                ]
            validation = _attach_review_audit(validation, existing_audit)
            proposed_values = build_successor_values(
                base_draft,
                review_edits=edited_extraction,
                validation=validation,
                needs_review=bool(validation.get("needs_review")),
                overall_confidence=float(
                    edited_extraction.get("overall_confidence")
                    or base_draft.overall_confidence
                    or 0.0
                ),
            )
            blocking_result = await session.execute(
                select(RegistrationOcrFieldDiff)
                .join(RegistrationOcrFieldDiff.ocr_run)
                .join(RegistrationOcrRun.decision)
                .options(
                    selectinload(
                        RegistrationOcrFieldDiff.ocr_run
                    ).selectinload(RegistrationOcrRun.decision)
                )
                .where(
                    RegistrationOcrRun.base_draft_id == base_draft.id,
                    RegistrationOcrFieldDiff.requires_review.is_(True),
                    RegistrationOcrReprocessDecision.successor_draft_id.is_(
                        None
                    ),
                    RegistrationOcrReprocessDecision.decision.in_(
                        ("REQUIRE_FIELD_REVIEW", "REQUIRE_ROSTER_REVIEW")
                    ),
                )
                .order_by(RegistrationOcrFieldDiff.field_path)
            )
            blocking_diffs = list(blocking_result.scalars().all())
            proposal_uuid = proposal_id_for(
                review_session.id, edit_request_id
            )
            issued_at = datetime.now(timezone.utc).replace(microsecond=0)
            resolutions, required_diff_ids = build_resolution_set(
                tenant_id=tenant_id,
                session_id=review_session.id,
                proposal_id=proposal_uuid,
                base_extraction=base_extraction,
                proposed_extraction=edited_extraction,
                assets=list(review_session.assets or []),
                layout_regions=(
                    base_draft.layout_regions
                    if isinstance(base_draft.layout_regions, dict)
                    else {}
                ),
                blocking_diffs=blocking_diffs,
                actor=actor,
                issued_at=issued_at,
            )
            if not resolutions:
                return RedirectResponse(
                    url=f"/registration-review/{session_id}", status_code=303
                )
            successor_id = uuid4()
            proposal = build_human_field_edit_proposal(
                tenant_id=tenant_id,
                session_id=review_session.id,
                edit_request_id=edit_request_id,
                base_draft=base_draft,
                tournament_slug=str(review_session.tournament_slug or ""),
                proposed_successor_draft_id=successor_id,
                proposed_values=proposed_values,
                resolutions=resolutions,
                required_blocking_diff_ids=required_diff_ids,
                actor=actor,
            )
            session.add(proposal)
            session.add_all(build_human_approval_rows(proposal))
            await session.commit()
        review_session_snapshot = review_session

    governance_client = RegistrationGovernanceClient.from_environment()
    if existing_gate_response is not None:
        gate_response = existing_gate_response
    else:
        async with async_session_maker() as session:
            current_draft = await latest_draft(session, session_uuid)
            if current_draft is None:
                raise _review_error(
                    "STALE_HUMAN_APPROVAL",
                    "El draft base ya no está disponible.",
                    status_code=409,
                )
        gate_response = await governance_client.adjudicate_human_field_edit(
            build_human_field_edit_gate_request(
                tenant_id=tenant_id,
                proposal=proposal,
                current_draft=current_draft,
                consuming_principal_id=str(actor["user_id"]),
            )
        )
        async with async_session_maker() as session:
            locked_result = await session.execute(
                select(RegistrationHumanFieldEditProposal)
                .options(
                    selectinload(RegistrationHumanFieldEditProposal.decision)
                )
                .where(RegistrationHumanFieldEditProposal.id == proposal.id)
                .with_for_update()
            )
            locked_proposal = locked_result.scalar_one()
            if locked_proposal.decision is None:
                session.add(
                    build_human_field_edit_decision_row(
                        locked_proposal, gate_response
                    )
                )
                await session.commit()

    decision_document = gate_response["human_field_edit_decision"]
    if gate_response.get("successor_authorized") is not True:
        raise _review_error(
            str((decision_document.get("reason_codes") or ["DENY_FIELD_EDIT"])[0]),
            "Zaubern no autorizó la corrección propuesta.",
            status_code=409,
            extra={"reason_codes": decision_document.get("reason_codes") or []},
        )

    parent_authorization = human_field_edit_parent_authorization(gate_response)
    successor_values = dict(proposal.proposed_values)
    draft_authorization_payload = build_draft_authorization_payload(
        review_session_snapshot,
        base_draft,
        successor_values=successor_values,
        mutation_type="human_field_edit",
        actor_id=actor.get("user_id"),
        operation_id=proposal.operation_id,
        new_draft_id=proposal.proposed_successor_draft_id,
        parent_authorization=parent_authorization,
    )
    draft_authorization = await governance_client.authorize_draft_version(
        draft_authorization_payload
    )

    try:
        async with async_session_maker() as session:
            result = await session.execute(
                select(RegistrationReviewSession)
                .options(selectinload(RegistrationReviewSession.drafts))
                .where(RegistrationReviewSession.id == session_uuid)
                .with_for_update()
            )
            review_session = result.scalar_one()
            current_actor = await _refresh_review_actor(session, actor)
            proposal_result = await session.execute(
                select(RegistrationHumanFieldEditProposal)
                .options(
                    selectinload(RegistrationHumanFieldEditProposal.approvals),
                    selectinload(RegistrationHumanFieldEditProposal.decision),
                    selectinload(RegistrationHumanFieldEditProposal.execution),
                )
                .where(RegistrationHumanFieldEditProposal.id == proposal.id)
                .with_for_update()
            )
            locked_proposal = proposal_result.scalar_one()
            if locked_proposal.execution is not None:
                return RedirectResponse(
                    url=f"/registration-review/{session_id}", status_code=303
                )
            locked_base = next(
                (
                    draft
                    for draft in review_session.drafts
                    if draft.id == locked_proposal.base_draft_id
                ),
                None,
            )
            if locked_base is None:
                raise _review_error(
                    "STALE_HUMAN_APPROVAL",
                    "El draft base ya no está disponible.",
                    status_code=409,
                )
            now = datetime.utcnow()
            for approval in locked_proposal.approvals:
                if (
                    approval.approver_principal_id
                    != str(current_actor["user_id"])
                    or approval.approver_role != str(current_actor["role"])
                    or approval.role_assignment_id
                    != str(current_actor["role_assignment_id"])
                    or approval.authorization_epoch
                    != str(current_actor["authorization_epoch"])
                ):
                    raise _review_error(
                        "APPROVER_BINDING_INVALID",
                        "La identidad o rol del aprobador cambió.",
                        status_code=409,
                    )
                if now < approval.not_before or now >= approval.expires_at:
                    raise _review_error(
                        "HUMAN_APPROVAL_EXPIRED",
                        "La aprobación expiró. Recarga y revisa nuevamente.",
                        status_code=409,
                    )
            successor = await insert_pre_authorized_draft_version(
                session,
                review_session,
                expected_draft=locked_base,
                successor_values=dict(locked_proposal.proposed_values),
                authorization_payload=draft_authorization_payload,
                authorization=draft_authorization,
                parent_authorization=parent_authorization,
            )
            execution, consumptions = build_human_field_execution_rows(
                proposal=locked_proposal,
                decision=locked_proposal.decision,
                successor=successor,
                principal_id=str(current_actor["user_id"]),
            )
            session.add(execution)
            session.add_all(consumptions)
            review_session.status = "ready"
            await session.commit()
    except IntegrityError as exc:
        raise _review_error(
            "HUMAN_APPROVAL_ALREADY_CONSUMED",
            "La aprobación ya fue consumida por otro sucesor.",
            status_code=409,
        ) from exc

    _log_registration_review_event(
        "draft_edited",
        session_id=session_uuid,
        status="ok",
        extra={
            "actor_id": actor.get("user_id"),
            "authority": "REG-S05",
            "proposal_id": str(proposal.id),
            "approvals": len(proposal.resolutions),
        },
    )

    return RedirectResponse(url=f"/registration-review/{session_id}", status_code=303)


@app.post("/api/registration-review/{session_id}/canonical-adopt")
async def adopt_canonical_review_fields(
    session_id: str, request: Request
) -> RedirectResponse:
    """Reject the retired canonical-adoption bypass."""
    _ensure_registration_review_access(request)
    raise _review_error(
        "canonical_promotion_requires_regs05_field_resolution",
        "La adopción canónica debe convertirse primero en resoluciones REG-S05 exactas.",
        status_code=409,
    )


@app.post("/api/registration-review/{session_id}/reject")
async def reject_registration_review_session(
    session_id: str, request: Request
) -> RedirectResponse:
    """Reject a review draft without deleting its evidence or audit trail."""
    _ensure_registration_review_access(request)
    actor = _review_session_actor(request)
    if not actor.get("user_id"):
        raise HTTPException(status_code=401, detail="Sesión inválida para rechazar el draft.")
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid review session ID") from exc

    form_data = await request.form()
    reason = str(form_data.get("reason") or "").strip()
    if len(reason) > 500:
        raise _review_error(
            "rejection_reason_too_long",
            "El motivo de rechazo no puede exceder 500 caracteres.",
        )

    async with async_session_maker() as session:
        result = await session.execute(
            select(RegistrationReviewSession)
            .options(selectinload(RegistrationReviewSession.drafts))
            .where(RegistrationReviewSession.id == session_uuid)
            .with_for_update()
        )
        review_session = result.scalar_one_or_none()
        if not review_session or not review_session.draft:
            raise HTTPException(status_code=404, detail="Review draft not found")
        _ensure_review_session_mutable(review_session)

        _rejected_at, rejected_at_iso = _review_event_timestamp()
        validation = (
            dict(review_session.draft.validation)
            if isinstance(review_session.draft.validation, dict)
            else {}
        )
        audit = _review_audit_state(validation)
        rejection_event = {
            "rejected_by": actor.get("user_id"),
            "rejected_role": actor.get("role"),
            "rejected_at": rejected_at_iso,
            "reason": reason or None,
        }
        audit["rejection_events"] = list(audit.get("rejection_events") or []) + [
            rejection_event
        ]
        audit["latest_rejection"] = rejection_event
        validation = _attach_review_audit(validation, audit)
        validation["ready_to_commit"] = False
        validation["needs_review"] = True

        review_session.status = "rejected"
        await append_draft_version(
            session,
            review_session,
            mutation_type="draft_rejected",
            actor_id=actor.get("user_id"),
            expected_draft=review_session.draft,
            validation=validation,
            needs_review=True,
        )
        await session.commit()
        _log_registration_review_event(
            "draft_rejected",
            session_id=review_session.id,
            status="rejected",
            extra={
                "actor_id": actor.get("user_id"),
                "reason_provided": bool(reason),
            },
        )

    return RedirectResponse(url=f"/registration-review/{session_id}", status_code=303)


@app.post("/api/registration-review/{session_id}/reprocess")
async def reprocess_registration_review_session(session_id: str, request: Request):
    """Record and adjudicate a new OCR run against an explicit immutable base."""
    _ensure_registration_review_access(request)
    actor = _review_session_actor(request)
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid review session ID") from exc
    form_data = await request.form()
    try:
        submitted_base_id = UUID(str(form_data.get("base_draft_id") or ""))
        submitted_base_version = int(form_data.get("base_draft_version") or 0)
        reprocess_request_id = UUID(
            str(form_data.get("reprocess_request_id") or "")
        )
    except (TypeError, ValueError) as exc:
        raise _review_error(
            "reprocess_base_missing",
            "La solicitud de reproceso no declara una versión base válida.",
        ) from exc
    submitted_base_hash = str(form_data.get("base_content_hash") or "")
    tenant_id = os.getenv("ZAUBERN_TENANT_ID", "samchat-prod")
    existing_run_id = None
    detected_provider = None

    # Preflight rejects already-stale UI requests before paying for another OCR run.
    async with async_session_maker() as session:
        result = await session.execute(
            select(RegistrationReviewSession)
            .options(
                selectinload(RegistrationReviewSession.assets),
                selectinload(RegistrationReviewSession.drafts),
            )
            .where(RegistrationReviewSession.id == session_uuid)
        )
        review_session = result.scalar_one_or_none()
        if not review_session:
            raise HTTPException(status_code=404, detail="Review session not found")
        _ensure_review_session_mutable(review_session)
        if not review_session.assets:
            raise HTTPException(status_code=400, detail="La sesión no tiene imágenes para reprocesar.")
        base_draft = review_session.draft
        if (
            base_draft is None
            or base_draft.id != submitted_base_id
            or int(base_draft.draft_version) != submitted_base_version
            or base_draft.content_hash != submitted_base_hash
        ):
            raise _review_error(
                "stale_reprocess_base",
                "El draft avanzó; recarga la revisión antes de reprocesar.",
                status_code=409,
            )
        existing_run_result = await session.execute(
            select(RegistrationOcrRun)
            .options(selectinload(RegistrationOcrRun.decision))
            .where(
                RegistrationOcrRun.reprocess_request_id
                == reprocess_request_id
            )
        )
        existing_run = existing_run_result.scalar_one_or_none()
        if existing_run is not None:
            if (
                existing_run.session_id != review_session.id
                or existing_run.base_draft_id != submitted_base_id
                or existing_run.base_content_hash != submitted_base_hash
            ):
                raise _review_error(
                    "reprocess_request_id_conflict",
                    "El identificador de reproceso ya está ligado a otra evidencia.",
                    status_code=409,
                )
            if existing_run.decision is not None:
                return RedirectResponse(
                    url=(
                        f"/registration-review/{session_id}"
                        f"?reprocess_decision={existing_run.decision.decision}"
                        "&idempotent=1"
                    ),
                    status_code=303,
                )
            existing_run_id = existing_run.id
        batch_binding_result = await session.execute(
            select(RegistrationBatchDocument.id).where(
                RegistrationBatchDocument.review_session_id == session_uuid
            )
        )
        _ensure_batch_reprocess_supported(
            batch_binding_exists=(
                batch_binding_result.scalar_one_or_none() is not None
            )
        )
        asset_payloads = [
            {
                "page_index": asset.page_index,
                "image_path": asset.image_path,
                "sha256": asset.sha256,
                "width": asset.width,
                "height": asset.height,
            }
            for asset in review_session.assets
        ]

    public_diffs: List[Dict[str, Any]]
    if existing_run_id is None:
        extraction, raw_payload, detected_provider, layout_regions = (
            await _process_review_assets(asset_payloads)
        )
        async with async_session_maker() as session:
            result = await session.execute(
                select(RegistrationReviewSession)
                .options(
                    selectinload(RegistrationReviewSession.assets),
                    selectinload(RegistrationReviewSession.drafts),
                )
                .where(RegistrationReviewSession.id == session_uuid)
                .with_for_update()
            )
            review_session = result.scalar_one()
            base_draft = next(
                (
                    draft
                    for draft in review_session.drafts
                    if draft.id == submitted_base_id
                ),
                None,
            )
            if (
                base_draft is None
                or int(base_draft.draft_version) != submitted_base_version
                or base_draft.content_hash != submitted_base_hash
            ):
                raise _review_error(
                    "reprocess_base_changed",
                    "La versión base ya no coincide con la evidencia declarada.",
                    status_code=409,
                )
            prepared = _prepare_review_draft_values(
                review_session,
                extraction,
                raw_payload,
                layout_regions=layout_regions,
                preserve_edits=False,
                base_draft=base_draft,
            )
            proposed_values = build_successor_values(base_draft, **prepared)
            candidate_run, candidate_diffs, public_diffs = build_ocr_run(
                tenant_id=tenant_id,
                session_id=review_session.id,
                reprocess_request_id=reprocess_request_id,
                base_draft=base_draft,
                assets=list(review_session.assets),
                proposed_values=proposed_values,
                provider=detected_provider,
                prompt_config_hash=_reprocess_prompt_config_hash(),
            )
            existing_result = await session.execute(
                select(RegistrationOcrRun)
                .options(
                    selectinload(RegistrationOcrRun.field_diffs),
                    selectinload(RegistrationOcrRun.decision),
                )
                .where(
                    RegistrationOcrRun.reprocess_request_id
                    == reprocess_request_id
                )
            )
            ocr_run = existing_result.scalar_one_or_none()
            if ocr_run is None:
                candidate_operation_id = candidate_run.operation_id
                session.add(ocr_run := candidate_run)
                for diff in candidate_diffs:
                    session.add(diff)
                try:
                    await session.commit()
                except IntegrityError:
                    # A concurrent retry won the immutable-run insert.
                    await session.rollback()
                    concurrent_result = await session.execute(
                        select(RegistrationOcrRun)
                        .options(
                            selectinload(RegistrationOcrRun.field_diffs),
                            selectinload(RegistrationOcrRun.decision),
                        )
                        .where(
                            RegistrationOcrRun.operation_id
                            == candidate_operation_id
                        )
                    )
                    ocr_run = concurrent_result.scalar_one()
                    public_diffs = public_field_diffs(ocr_run.field_diffs)
            elif ocr_run.decision is not None:
                return RedirectResponse(
                    url=(
                        f"/registration-review/{session_id}"
                        f"?reprocess_decision={ocr_run.decision.decision}"
                        "&idempotent=1"
                    ),
                    status_code=303,
                )
            else:
                public_diffs = public_field_diffs(ocr_run.field_diffs)
            existing_run_id = ocr_run.id

    async with async_session_maker() as session:
        session_result = await session.execute(
            select(RegistrationReviewSession)
            .options(selectinload(RegistrationReviewSession.drafts))
            .where(RegistrationReviewSession.id == session_uuid)
            .with_for_update()
        )
        review_session = session_result.scalar_one()
        current_draft = review_session.draft
        if current_draft is None:
            raise _review_error(
                "reprocess_current_draft_missing",
                "La sesión no tiene una versión vigente para adjudicar.",
                status_code=409,
            )
        run_result = await session.execute(
            select(RegistrationOcrRun)
            .options(
                selectinload(RegistrationOcrRun.field_diffs),
                selectinload(RegistrationOcrRun.decision),
            )
            .where(RegistrationOcrRun.id == existing_run_id)
            .with_for_update()
        )
        ocr_run = run_result.scalar_one()
        if ocr_run.decision is not None:
            return RedirectResponse(
                url=(
                    f"/registration-review/{session_id}"
                    f"?reprocess_decision={ocr_run.decision.decision}"
                    "&idempotent=1"
                ),
                status_code=303,
            )
        public_diffs = public_field_diffs(ocr_run.field_diffs)
        batch_binding_result = await session.execute(
            select(RegistrationBatchDocument.id)
            .where(RegistrationBatchDocument.review_session_id == session_uuid)
            .with_for_update()
        )
        _ensure_batch_reprocess_staff_preserved(
            batch_binding_exists=(
                batch_binding_result.scalar_one_or_none() is not None
            ),
            current_extraction=_get_review_extraction(current_draft),
            proposed_extraction=ocr_run.proposed_extraction or {},
        )
        previous_run_result = await session.execute(
            select(RegistrationOcrRun.id)
            .join(
                RegistrationOcrReprocessDecision,
                RegistrationOcrReprocessDecision.ocr_run_id
                == RegistrationOcrRun.id,
            )
            .where(
                RegistrationOcrReprocessDecision.successor_draft_id
                == ocr_run.base_draft_id
            )
            .order_by(RegistrationOcrRun.created_at.desc())
            .limit(1)
        )
        previous_ocr_run_id = previous_run_result.scalar_one_or_none()
        successor_draft_id = uuid4()
        gate_request = build_reprocess_gate_request(
            tenant_id=tenant_id,
            run=ocr_run,
            current_draft=current_draft,
            public_diffs=public_diffs,
            successor_draft_id=successor_draft_id,
            previous_ocr_run_id=previous_ocr_run_id,
        )
        gate_response = await RegistrationGovernanceClient.from_environment().adjudicate_reprocess(
            gate_request
        )
        event = gate_response.get("reprocess_decision") or {}
        receipt = gate_response.get("reprocess_receipt") or {}
        if (
            receipt.get("verified") is not True
            or not event.get("decision_id")
            or not receipt.get("receipt_id")
        ):
            raise RegistrationGovernanceDenied(
                "EVIDENCE_WRITE_FAILED_FAIL_CLOSED",
                "Zaubern returned an incomplete reprocess adjudication",
            )
        if gate_response.get("successor_authorized") is True:
            successor = await append_draft_version(
                session,
                review_session,
                mutation_type="ocr_reprocessed",
                actor_id=actor.get("user_id"),
                expected_draft=current_draft,
                operation_id=ocr_run.operation_id,
                new_draft_id=successor_draft_id,
                parent_authorization=reprocess_parent_authorization(gate_response),
                ocr_raw=ocr_run.proposed_ocr_raw,
                extraction=ocr_run.proposed_extraction,
                review_edits=ocr_run.proposed_extraction,
                validation=ocr_run.proposed_validation,
                layout_regions=ocr_run.proposed_layout_regions,
                overall_confidence=float(
                    (ocr_run.proposed_extraction or {}).get("overall_confidence")
                    or 0.0
                ),
                needs_review=bool(
                    (ocr_run.proposed_validation or {}).get("needs_review")
                ),
            )
            if successor.content_hash != ocr_run.proposed_snapshot_hash:
                raise RegistrationGovernanceDenied(
                    "REPROCESS_SUCCESSOR_HASH_MISMATCH",
                    "REG-S02 successor does not match the adjudicated snapshot",
                )
        decision = build_reprocess_decision_row(
            run=ocr_run,
            successor_draft_id=successor_draft_id,
            response=gate_response,
        )
        session.add(decision)
        review_session.provider = detected_provider or review_session.provider
        review_session.status = "ready"
        review_session.error_message = None
        await session.commit()

    return RedirectResponse(
        url=(
            f"/registration-review/{session_id}"
            f"?reprocess_decision={decision.decision}"
        ),
        status_code=303,
    )


@app.post("/api/registration-review/{session_id}/assets")
async def append_assets_to_registration_review_session(session_id: str, request: Request):
    """Adjudicate one immutable page manifest before admitting assets or a successor."""
    _ensure_registration_review_access(request)
    actor = _review_session_actor(request)
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid review session ID") from exc

    form_data = await request.form()
    try:
        submitted_base_id = UUID(str(form_data.get("base_draft_id") or ""))
        submitted_base_version = int(form_data.get("base_draft_version") or 0)
        page_append_request_id = UUID(
            str(form_data.get("page_append_request_id") or "")
        )
    except (TypeError, ValueError) as exc:
        raise _review_error(
            "page_append_base_missing",
            "La solicitud de anexado no declara una versión base válida.",
        ) from exc
    submitted_base_hash = str(form_data.get("base_content_hash") or "")
    uploads = [upload for upload in form_data.getlist("files") if getattr(upload, "filename", None)]
    if not uploads:
        raise _review_error("missing_files", "Sube al menos una imagen nueva.")
    if len(uploads) > REVIEW_SESSION_MAX_FILES:
        raise _review_error(
            "too_many_files",
            f"Solo se permiten hasta {REVIEW_SESSION_MAX_FILES} imágenes por operación.",
        )

    existing_attempt_id = None
    asset_payloads: List[Dict[str, Any]] = []
    next_index = 1
    async with async_session_maker() as session:
        result = await session.execute(
            select(RegistrationReviewSession)
            .options(
                selectinload(RegistrationReviewSession.assets),
                selectinload(RegistrationReviewSession.drafts),
            )
            .where(RegistrationReviewSession.id == session_uuid)
        )
        review_session = result.scalar_one_or_none()
        if not review_session or not review_session.draft:
            raise HTTPException(status_code=404, detail="Review session not found")
        _ensure_review_session_mutable(review_session)
        if len(review_session.assets) >= REVIEW_SESSION_MAX_FILES:
            raise _review_error(
                "too_many_files",
                f"Solo se permiten hasta {REVIEW_SESSION_MAX_FILES} páginas por revisión.",
            )
        base_draft = review_session.draft
        if (
            base_draft.id != submitted_base_id
            or int(base_draft.draft_version) != submitted_base_version
            or base_draft.content_hash != submitted_base_hash
        ):
            raise _review_error(
                "stale_page_append_base",
                "El draft avanzó; recarga la revisión antes de anexar páginas.",
                status_code=409,
            )
        attempt_result = await session.execute(
            select(RegistrationPageAppendAttempt)
            .options(selectinload(RegistrationPageAppendAttempt.decision))
            .where(
                RegistrationPageAppendAttempt.page_append_request_id
                == page_append_request_id
            )
        )
        existing_attempt = attempt_result.scalar_one_or_none()
        if existing_attempt is not None:
            if (
                existing_attempt.session_id != review_session.id
                or existing_attempt.base_draft_id != submitted_base_id
                or existing_attempt.base_content_hash != submitted_base_hash
            ):
                raise _review_error(
                    "page_append_request_id_conflict",
                    "El identificador de anexado ya está ligado a otra evidencia.",
                    status_code=409,
                )
            if existing_attempt.decision is not None:
                return RedirectResponse(
                    url=(
                        f"/registration-review/{session_id}"
                        f"?page_composition_decision="
                        f"{existing_attempt.decision.decision}&idempotent=1"
                    ),
                    status_code=303,
                )
            existing_attempt_id = existing_attempt.id
        next_index = (
            max((asset.page_index for asset in review_session.assets), default=0)
            or 0
        ) + 1
        asset_payloads = [
            {
                "page_index": asset.page_index,
                "image_path": asset.image_path,
                "sha256": asset.sha256,
                "width": asset.width,
                "height": asset.height,
            }
            for asset in review_session.assets
        ]

    detected_provider = None
    if existing_attempt_id is None:
        stored_assets = await _store_review_uploads(
            session_uuid,
            uploads,
            start_index=next_index,
            storage_namespace=f"append-{page_append_request_id}",
        )
        if not stored_assets:
            raise HTTPException(
                status_code=400, detail="No pude guardar las nuevas imágenes."
            )
        incoming_extraction, incoming_raw, detected_provider, incoming_layout = await _process_review_assets(stored_assets)
        async with async_session_maker() as session:
            result = await session.execute(
                select(RegistrationReviewSession)
                .options(
                    selectinload(RegistrationReviewSession.assets),
                    selectinload(RegistrationReviewSession.drafts),
                )
                .where(RegistrationReviewSession.id == session_uuid)
                .with_for_update()
            )
            review_session = result.scalar_one()
            base_draft = next(
                (
                    draft
                    for draft in review_session.drafts
                    if draft.id == submitted_base_id
                ),
                None,
            )
            if (
                base_draft is None
                or int(base_draft.draft_version) != submitted_base_version
                or base_draft.content_hash != submitted_base_hash
            ):
                raise _review_error(
                    "page_append_base_changed",
                    "La versión base cambió mientras se procesaban las páginas.",
                    status_code=409,
                )
            base_extraction = _get_review_extraction(base_draft)
            existing_layout = (
                base_draft.layout_regions
                if isinstance(base_draft.layout_regions, dict)
                else {}
            )
            merged_extraction, merged_raw, merged_layout = (
                _append_review_pages_to_extraction(
                    base_extraction,
                    incoming_extraction=incoming_extraction,
                    incoming_raw={
                        "provider": detected_provider,
                        "page_count": len(review_session.assets)
                        + len(stored_assets),
                        "pages": list((base_draft.ocr_raw or {}).get("pages") or [])
                        + list((incoming_raw or {}).get("pages") or []),
                    },
                    incoming_layout=incoming_layout,
                    existing_layout=existing_layout,
                )
            )
            current_manifest = existing_page_manifest(
                session_id=review_session.id,
                base_draft=base_draft,
                assets=list(review_session.assets),
            )
            (
                append_ocr_run_id,
                operation_id,
                staged_assets,
                appended_manifest,
            ) = staged_page_manifest(
                session_id=review_session.id,
                base_draft=base_draft,
                page_append_request_id=page_append_request_id,
                stored_assets=stored_assets,
            )
            composed_manifest = proposed_page_manifest(
                current_manifest, appended_manifest
            )
            prepared = _prepare_review_draft_values(
                review_session,
                merged_extraction,
                merged_raw,
                layout_regions=merged_layout,
                preserve_edits=False,
                base_draft=base_draft,
            )
            proposed_values = build_successor_values(
                base_draft,
                **prepared,
                page_manifest_hash=page_composition_sha256_binding(
                    composed_manifest
                ),
            )
            candidate_attempt = build_page_append_attempt(
                session_id=review_session.id,
                page_append_request_id=page_append_request_id,
                base_draft=base_draft,
                provider=detected_provider,
                prompt_config_hash=_reprocess_prompt_config_hash(),
                append_ocr_run_id=append_ocr_run_id,
                operation_id=operation_id,
                existing_manifest=current_manifest,
                appended_manifest=appended_manifest,
                staged_assets=staged_assets,
                incoming_extraction=incoming_extraction,
                incoming_ocr_raw=incoming_raw or {},
                incoming_layout_regions=incoming_layout or {},
                proposed_values=proposed_values,
            )
            session.add(candidate_attempt)
            try:
                await session.commit()
                existing_attempt_id = candidate_attempt.id
            except IntegrityError:
                await session.rollback()
                concurrent = await session.execute(
                    select(RegistrationPageAppendAttempt).where(
                        RegistrationPageAppendAttempt.page_append_request_id
                        == page_append_request_id
                    )
                )
                existing_attempt_id = concurrent.scalar_one().id

    tenant_id = os.getenv("ZAUBERN_TENANT_ID", "samchat-prod")
    async with async_session_maker() as session:
        session_result = await session.execute(
            select(RegistrationReviewSession)
            .options(selectinload(RegistrationReviewSession.drafts))
            .where(RegistrationReviewSession.id == session_uuid)
            .with_for_update()
        )
        review_session = session_result.scalar_one()
        current_draft = review_session.draft
        attempt_result = await session.execute(
            select(RegistrationPageAppendAttempt)
            .options(selectinload(RegistrationPageAppendAttempt.decision))
            .where(RegistrationPageAppendAttempt.id == existing_attempt_id)
            .with_for_update()
        )
        attempt = attempt_result.scalar_one()
        if attempt.decision is not None:
            return RedirectResponse(
                url=(
                    f"/registration-review/{session_id}"
                    f"?page_composition_decision={attempt.decision.decision}"
                    "&idempotent=1"
                ),
                status_code=303,
            )
        base_draft = next(
            (
                draft
                for draft in review_session.drafts
                if draft.id == attempt.base_draft_id
            ),
            None,
        )
        if base_draft is None or current_draft is None:
            raise _review_error(
                "page_composition_base_missing",
                "No existe la versión base para adjudicar la composición.",
                status_code=409,
            )
        successor_draft_id = uuid4()
        gate_response = await RegistrationGovernanceClient.from_environment().adjudicate_page_composition(
            build_page_composition_gate_request(
                tenant_id=tenant_id,
                tournament_slug=review_session.tournament_slug,
                attempt=attempt,
                current_draft=current_draft,
                base_extraction=_get_review_extraction(base_draft),
                successor_draft_id=successor_draft_id,
            )
        )
        event = gate_response.get("page_composition_decision") or {}
        receipt = gate_response.get("page_composition_receipt") or {}
        if (
            receipt.get("verified") is not True
            or not event.get("decision_id")
            or not receipt.get("receipt_id")
        ):
            raise RegistrationGovernanceDenied(
                "EVIDENCE_WRITE_FAILED_FAIL_CLOSED",
                "Zaubern returned an incomplete page composition adjudication",
            )
        if gate_response.get("successor_authorized") is True:
            successor = await append_draft_version(
                session,
                review_session,
                mutation_type="pages_appended",
                actor_id=actor.get("user_id"),
                expected_draft=current_draft,
                operation_id=attempt.operation_id,
                new_draft_id=successor_draft_id,
                parent_authorization=page_composition_parent_authorization(
                    gate_response
                ),
                ocr_raw=attempt.proposed_ocr_raw,
                extraction=attempt.proposed_extraction,
                review_edits=attempt.proposed_extraction,
                validation=attempt.proposed_validation,
                layout_regions=attempt.proposed_layout_regions,
                page_manifest_hash=attempt.proposed_page_manifest_hash,
                overall_confidence=float(
                    (attempt.proposed_extraction or {}).get(
                        "overall_confidence"
                    )
                    or 0.0
                ),
                needs_review=bool(
                    (attempt.proposed_validation or {}).get("needs_review")
                ),
            )
            if successor.content_hash != attempt.proposed_snapshot_hash:
                raise RegistrationGovernanceDenied(
                    "PAGE_COMPOSITION_SUCCESSOR_HASH_MISMATCH",
                    "REG-S02 successor does not match the adjudicated composition",
                )
            for asset in admitted_asset_rows(
                attempt=attempt,
                successor_draft_id=successor_draft_id,
                response=gate_response,
            ):
                session.add(asset)
        decision = build_page_composition_decision_row(
            attempt=attempt,
            successor_draft_id=successor_draft_id,
            response=gate_response,
        )
        session.add(decision)
        review_session.provider = detected_provider or review_session.provider
        review_session.status = "ready"
        review_session.error_message = None
        await session.commit()

    return RedirectResponse(
        url=(
            f"/registration-review/{session_id}"
            f"?page_composition_decision={decision.decision}"
        ),
        status_code=303,
    )


@app.post("/api/registration-review/{session_id}/commit")
async def commit_registration_review_session(session_id: str, request: Request):
    """Commit a reviewed draft into Team/Player/OCRRegistration tables."""
    _ensure_registration_review_access(request)
    actor = _review_session_actor(request)
    if not actor.get("user_id"):
        raise HTTPException(status_code=401, detail="Sesión inválida para aprobar la captura.")
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid review session ID") from exc

    async with async_session_maker() as session:
        result = await session.execute(
            select(RegistrationReviewSession)
            .options(
                selectinload(RegistrationReviewSession.assets),
                selectinload(RegistrationReviewSession.drafts),
            )
            .where(RegistrationReviewSession.id == session_uuid)
            .with_for_update()
        )
        review_session = result.scalar_one_or_none()
        if not review_session:
            raise HTTPException(status_code=404, detail="Review session not found")
        if not review_session.draft:
            raise _review_error(
                "blocked",
                "La sesión no tiene un draft listo para capturar.",
                extra={
                    "status": "blocked",
                    "blockers": [
                        {
                            "code": "DRAFT_MISSING",
                            "field": "draft",
                            "message": "La sesión no tiene draft activo para capturar.",
                        }
                    ],
                    "warnings": [],
                },
            )
        _ensure_review_session_mutable(review_session)
        _ensure_review_session_not_rejected(review_session)

        await session.execute(
            select(RegistrationReviewDraft)
            .where(RegistrationReviewDraft.id == review_session.draft.id)
            .with_for_update()
        )
        batch_binding_result = await session.execute(
            select(RegistrationBatchDocument.id)
            .where(RegistrationBatchDocument.review_session_id == session_uuid)
            .with_for_update()
        )
        batch_binding_exists = batch_binding_result.scalar_one_or_none() is not None

        form_data = await request.form()
        extraction = _apply_review_form_edits(form_data, _get_review_extraction(review_session.draft))
        try:
            submitted_draft_version = int(form_data.get("draft_version") or 0)
        except (TypeError, ValueError):
            submitted_draft_version = 0
        approved_at_dt, approved_at_iso = _review_event_timestamp()
        commit_request_id = secrets.token_hex(12)
        review_session.tournament_slug = (form_data.get("tournament_slug") or review_session.tournament_slug or "").strip() or None
        existing_audit = _review_audit_state(
            review_session.draft.validation if isinstance(review_session.draft.validation, dict) else None
        )
        draft_incident_policy = copy.deepcopy(
            existing_audit.get("incident_policy")
            or (
                review_session.draft.validation.get("incident_policy")
                if isinstance(review_session.draft.validation, dict)
                else {}
            )
            or {}
        )
        existing_audit["extraction_metadata"] = existing_audit.get("extraction_metadata") or _build_review_extraction_metadata(
            review_session.draft.ocr_raw if isinstance(review_session.draft.ocr_raw, dict) else None,
            extraction,
            review_session=review_session,
            assets=list(review_session.assets or []),
        )
        validation = _build_review_commit_validation(
            extraction,
            _build_review_validation(
                extraction,
                raw_payload=review_session.draft.ocr_raw if isinstance(review_session.draft.ocr_raw, dict) else None,
            ),
            review_session=review_session,
        )
        if batch_binding_exists:
            validation = _attach_batch_staff_governance_blocker(validation)
        if not draft_incident_policy:
            draft_incident_policy = copy.deepcopy(
                validation.get("incident_policy") or {}
            )
        existing_audit["draft_incident_policy"] = copy.deepcopy(
            draft_incident_policy
        )
        existing_audit["commit_incident_policy"] = copy.deepcopy(
            validation.get("incident_policy") or {}
        )
        existing_audit["incident_policy"] = copy.deepcopy(
            validation.get("incident_policy") or {}
        )
        existing_audit["policy_changed_at_commit"] = draft_incident_policy != (
            validation.get("incident_policy") or {}
        )
        validation = _attach_review_audit(validation, existing_audit)
        unresolved_reprocess_result = await session.execute(
            select(RegistrationOcrReprocessDecision.id)
            .join(
                RegistrationOcrRun,
                RegistrationOcrReprocessDecision.ocr_run_id
                == RegistrationOcrRun.id,
            )
            .where(
                RegistrationOcrRun.base_draft_id
                == review_session.draft.id,
                RegistrationOcrReprocessDecision.successor_draft_id.is_(
                    None
                ),
                RegistrationOcrReprocessDecision.decision.in_(
                    (
                        "REQUIRE_FIELD_REVIEW",
                        "REQUIRE_ROSTER_REVIEW",
                        "DENY_REPROCESS_SUCCESSOR",
                    )
                ),
            )
            .limit(1)
        )
        if unresolved_reprocess_result.scalar_one_or_none() is not None:
            validation = _attach_unresolved_reprocess_blocker(validation)
        team_payload = extraction.get("team") or {}
        team_name = (team_payload.get("name") or "").strip()
        players_payload = [
            player
            for player in (extraction.get("players") or [])
            if _player_has_usable_signal(player)
        ]
        batch_photo_source = review_session.source == "batch_admission"
        photo_players = list(extraction.get("players") or [])
        if batch_photo_source:
            photo_players = _batch_photo_players(photo_players, review_session.draft)
        photo_players = [p for p in photo_players if _player_has_usable_signal(p)]
        tournament_slug = (review_session.tournament_slug or "").strip() or None

        if not tournament_slug:
            validation.setdefault("blockers", []).append(
                {
                    "code": "REVIEW_NOT_READY",
                    "field": "tournament_slug",
                    "message": "Selecciona el torneo antes de capturar.",
                }
            )
            validation["blockers"] = _dedupe_review_items(validation.get("blockers") or [])
            validation["ready_to_commit"] = False

        copa_db = None
        photo_artifacts: Dict[int, Dict[str, Any]] = {}
        if not validation.get("blockers") and tournament_slug:
            copa_db = CopaTelmexDB(session)
            layout_regions = review_session.draft.layout_regions if isinstance(review_session.draft.layout_regions, dict) else {}
            photo_artifacts = _build_review_photo_artifacts(
                team_id=review_session.id,
                players_payload=photo_players,
                assets=list(review_session.assets or []),
                layout_regions=layout_regions,
                batch_source=batch_photo_source,
            )
            existing_photo_records = await copa_db.get_player_photo_fingerprints_by_tournament(tournament_slug)
            incident_policy = _build_registration_incident_policy(
                extraction,
                photo_artifacts=photo_artifacts,
                existing_photo_records=existing_photo_records,
            )
            validation = _build_review_commit_validation(
                extraction,
                _build_review_validation(
                    extraction,
                    raw_payload=review_session.draft.ocr_raw if isinstance(review_session.draft.ocr_raw, dict) else None,
                ),
                review_session=review_session,
                incident_policy=incident_policy,
            )
            existing_audit["draft_incident_policy"] = copy.deepcopy(draft_incident_policy)
            existing_audit["commit_incident_policy"] = copy.deepcopy(incident_policy)
            existing_audit["incident_policy"] = copy.deepcopy(incident_policy)
            existing_audit["policy_changed_at_commit"] = draft_incident_policy != incident_policy
            validation = _attach_review_audit(validation, existing_audit)

        if submitted_draft_version != _review_draft_version(review_session.draft):
            validation.setdefault("blockers", []).append(
                {
                    "code": "STALE_GOVERNANCE_DECISION",
                    "field": "draft_version",
                    "message": "El draft cambió desde que se abrió. Recarga antes de aprobar.",
                }
            )
            validation["blockers"] = _dedupe_review_items(validation.get("blockers") or [])
            validation["ready_to_commit"] = False

        manager_payload = extraction.get("manager") or {}
        copa_db = copa_db or CopaTelmexDB(session)
        team_chat_id = review_session.telegram_chat_id if review_session.telegram_chat_id is not None else None
        team = None
        reserved_team_id = uuid4()
        governance_result = None
        governance_client = None
        persistence_capability = None
        if not validation.get("blockers"):
            try:
                team = await copa_db.get_team_by_name(
                    name=team_name,
                    category=team_payload.get("category"),
                    telegram_chat_id=team_chat_id,
                    tournament_slug=tournament_slug,
                )
                if team:
                    reserved_team_id = team.id
                    proposed_team_state = {
                        "tournament_slug": tournament_slug,
                        "gender": team_payload.get("gender"),
                        "category": team_payload.get("category"),
                        "league": team_payload.get("league"),
                        "representative_name": manager_payload.get("name"),
                        "state": team_payload.get("state"),
                        "municipality": team_payload.get("municipality"),
                        "contact_phone": manager_payload.get("phone"),
                        "contact_email": manager_payload.get("email"),
                    }
                    conflicting_fields = sorted(
                        field
                        for field, proposed_value in proposed_team_state.items()
                        if proposed_value not in (None, "")
                        and getattr(team, field, None) != proposed_value
                    )
                    if conflicting_fields:
                        raise PersistenceAuthorityDenied(
                            "POSTCOMMIT_TEAM_SUCCESSOR_REQUIRED",
                            "existing committed Team differs in fields: "
                            + ",".join(conflicting_fields),
                        )
                governance_client = RegistrationGovernanceClient.from_environment()
                governance_request = build_preauthorization_request(
                    tenant_id=os.getenv("SAMCHAT_GOVERNANCE_TENANT_ID", "samchat-prod"),
                    draft_id=str(review_session.draft.id),
                    draft_version=_review_draft_version(review_session.draft),
                    team_id=str(reserved_team_id),
                    tournament_slug=str(tournament_slug),
                    original_extraction=(
                        review_session.draft.extraction
                        if isinstance(review_session.draft.extraction, dict)
                        else {}
                    ),
                    proposed_extraction=extraction,
                    assets=list(review_session.assets or []),
                    layout_regions=(
                        review_session.draft.layout_regions
                        if isinstance(review_session.draft.layout_regions, dict)
                        else {}
                    ),
                    incident_policy=(
                        validation.get("incident_policy")
                        if isinstance(validation.get("incident_policy"), dict)
                        else {}
                    ),
                )
                governance_result = await governance_client.preauthorize(governance_request)
                persistence_capability = issue_registration_persistence_capability(
                    governance_result,
                    tenant_id=str(governance_request["tenant_id"]),
                    draft_id=str(review_session.draft.id),
                    draft_version=_review_draft_version(review_session.draft),
                    team_id=str(reserved_team_id),
                )
                copa_db.bind_persistence_authority(persistence_capability)
            except (RegistrationGovernanceDenied, PersistenceAuthorityDenied) as exc:
                validation.setdefault("blockers", []).append(
                    {
                        "code": exc.reason_code,
                        "field": "governance",
                        "message": exc.detail,
                    }
                )
                validation["blockers"] = _dedupe_review_items(validation.get("blockers") or [])
                validation["ready_to_commit"] = False

        if validation.get("blockers"):
            commit_audit = _build_commit_audit_envelope(
                review_session=review_session,
                draft=review_session.draft,
                actor=actor,
                validation=validation,
                extraction=extraction,
                outcome="blocked",
                commit_request_id=commit_request_id,
                approved_at=approved_at_iso,
            )
            audit = _review_audit_state(validation)
            audit["approved_by"] = commit_audit["approved_by"]
            audit["approved_at"] = approved_at_iso
            audit["latest_commit"] = commit_audit
            audit["commit_events"] = list(audit.get("commit_events") or []) + [commit_audit]
            validation = _attach_review_audit(validation, audit)
            await append_draft_version(
                session,
                review_session,
                mutation_type="commit_blocked",
                actor_id=actor.get("user_id"),
                expected_draft=review_session.draft,
                review_edits=extraction,
                validation=validation,
                needs_review=True,
            )
            review_session.status = "ready"
            await session.commit()
            _log_registration_review_event(
                "commit_blocked",
                session_id=review_session.id,
                status="blocked",
                extra={
                    "actor_id": actor.get("user_id"),
                    "blockers": len(validation.get("blockers") or []),
                    "players": len(list(extraction.get("players") or [])),
                },
            )
            raise _review_error(
                "blocked",
                "La revisión tiene bloqueos y no se puede capturar todavía.",
                extra={
                    "status": "blocked",
                    "blockers": validation.get("blockers") or [],
                    "warnings": validation.get("warnings") or [],
                },
            )

        if not team:
            team = await copa_db.create_team(
                name=team_name,
                telegram_chat_id=review_session.telegram_chat_id,
                team_id=reserved_team_id,
                tournament_slug=tournament_slug,
                gender=team_payload.get("gender"),
                category=team_payload.get("category"),
                league=team_payload.get("league"),
                representative_name=manager_payload.get("name"),
                contact_phone=manager_payload.get("phone"),
                contact_email=manager_payload.get("email"),
                state=team_payload.get("state"),
                municipality=team_payload.get("municipality"),
                telegram_user_id=review_session.telegram_user_id,
                roster_image_path=_storage_relative_path(review_session.assets[0].image_path) if review_session.assets else None,
            )
        # Existing committed Team rows are never edited by REG-S06. Any
        # differing metadata was blocked above and must go through REG-S07.

        layout_regions = review_session.draft.layout_regions if isinstance(review_session.draft.layout_regions, dict) else {}
        photo_artifacts = _build_review_photo_artifacts(
            team_id=team.id,
            players_payload=photo_players,
            assets=list(review_session.assets or []),
            layout_regions=layout_regions,
            batch_source=batch_photo_source,
        )

        created_players = 0
        skipped_players = 0
        updated_player_photos = 0
        provisional_players = []
        roster_decision = governance_result["roster_decision"]
        preauthorization_receipt = governance_result["preauthorization_receipt"]
        incident_policy = (
            validation.get("incident_policy")
            if isinstance(validation.get("incident_policy"), dict)
            else {}
        )
        blocked_player_indexes = _players_blocked_by_incident_policy(
            incident_policy
        )
        for idx, player_payload in enumerate(players_payload, 1):
            if idx in blocked_player_indexes:
                skipped_players += 1
                continue
            full_name = (player_payload.get("name") or "").strip()
            if not full_name:
                skipped_players += 1
                continue
            first_name = (player_payload.get("first_name") or "").strip()
            last_name = " ".join(
                part
                for part in [
                    (player_payload.get("paternal_surname") or "").strip(),
                    (player_payload.get("maternal_surname") or "").strip(),
                ]
                if part
            ).strip()
            if not first_name or not last_name:
                first_name, last_name = _split_player_name(full_name)

            birth_date = _parse_birth_date(player_payload.get("birth_date"))
            raw_curp = (player_payload.get("curp") or "").strip().upper() or None
            curp, curp_truncated = _normalize_curp_for_storage(raw_curp)
            player_result = next(
                (
                    item
                    for item in (incident_policy.get("player_results") or [])
                    if int(item.get("player_index") or 0) == idx
                ),
                {},
            )
            player_needs_review = (
                bool(player_payload.get("needs_review"))
                or bool(player_result.get("incidents"))
                or curp_truncated
                or bool(raw_curp and curp and len(curp) != 18)
            )
            existing = None
            if curp:
                existing = await copa_db.get_player_by_curp(curp)
            if not existing:
                existing = await copa_db.get_player_by_team_and_identity(
                    team_id=team.id,
                    first_name=first_name,
                    last_name=last_name,
                    birth_date=birth_date,
                )
            player_photo = photo_artifacts.get(idx) or {}
            if existing:
                # REG-003 does not mutate an already active identity through a
                # create-roster authorization. Existing-player correction needs
                # its own before/after finality contract.
                skipped_players += 1
                continue

            verification_notes = f"Capturado desde revision web {review_session.id}"
            if curp_truncated and raw_curp:
                verification_notes += f" | CURP truncado para persistencia: {raw_curp}"

            player = await copa_db.create_player(
                team_id=team.id,
                first_name=first_name,
                last_name=last_name,
                birth_date=birth_date,
                curp=curp,
                photo_path=player_photo.get("photo_path"),
                photo_sha256=player_photo.get("photo_sha256"),
                photo_ahash=player_photo.get("photo_ahash"),
                ocr_confidence=float(player_payload.get("confidence") or 0.0),
                needs_review=player_needs_review,
                verified_by_human=True,
                verification_notes=verification_notes,
                roster_index=idx,
                governance_state="PENDING_FINALITY",
                governance_draft_id=str(review_session.draft.id),
                governance_draft_version=_review_draft_version(review_session.draft),
                governance_decision_id=str(roster_decision["decision_id"]),
                roster_draft_binding=str(roster_decision["roster_draft_binding"]),
                preauthorization_receipt_id=str(preauthorization_receipt["receipt_id"]),
            )
            provisional_players.append(player)
            created_players += 1

        database_transaction_id = f"samchat-tx-{secrets.token_hex(12)}"
        for player in provisional_players:
            provisional_row = governed_player_row(player)
            try:
                finality = await governance_client.finalize(
                    {
                        "tenant_id": os.getenv("SAMCHAT_GOVERNANCE_TENANT_ID", "samchat-prod"),
                        "draft_id": str(review_session.draft.id),
                        "draft_version": _review_draft_version(review_session.draft),
                        "player_slot": int(player.roster_index or 0),
                        "player_id": str(player.id),
                        "roster_draft_binding": str(roster_decision["roster_draft_binding"]),
                        "preauthorization_receipt_id": str(preauthorization_receipt["receipt_id"]),
                        "cas_succeeded": True,
                        "database_transaction_id": database_transaction_id,
                        "provisional_row": provisional_row,
                        "post_execution_row": provisional_row,
                        "blocking_incident_count": 0,
                    }
                )
                await copa_db.finalize_player(player, finality)
            except (RegistrationGovernanceDenied, PersistenceAuthorityDenied) as exc:
                raise _review_error(
                    "governance_finality_denied",
                    "Zaubern no confirmó la finalidad; no se guardó ningún jugador.",
                    extra={"reason_code": exc.reason_code},
                ) from exc

        commit_audit = _build_commit_audit_envelope(
            review_session=review_session,
            draft=review_session.draft,
            actor=actor,
            validation=validation,
            extraction=extraction,
            outcome="committed",
            commit_request_id=commit_request_id,
            approved_at=approved_at_iso,
        )
        audit = _review_audit_state(validation)
        audit["approved_by"] = commit_audit["approved_by"]
        audit["approved_at"] = approved_at_iso
        audit["latest_commit"] = commit_audit
        audit["commit_events"] = list(audit.get("commit_events") or []) + [commit_audit]
        validation = _attach_review_audit(validation, audit)

        await copa_db.create_ocr_registration(
            telegram_chat_id=review_session.telegram_chat_id or 0,
            telegram_user_id=review_session.telegram_user_id,
            team_id=team.id,
            ocr_result={
                "provider": review_session.provider,
                "session_id": str(review_session.id),
                "source": "web_review",
                "assets": [_session_asset_payload(asset) for asset in review_session.assets],
                "extraction": extraction,
                "audit": commit_audit,
                "extraction_metadata": copy.deepcopy(audit.get("extraction_metadata") or {}),
            },
            validation_result=validation,
        )

        review_session.status = "committed"
        review_session.committed_team_id = team.id
        review_session.approved_at = approved_at_dt
        review_session.committed_at = approved_at_dt
        await append_draft_version(
            session,
            review_session,
            mutation_type="commit_succeeded",
            actor_id=actor.get("user_id"),
            expected_draft=review_session.draft,
            review_edits=extraction,
            validation=validation,
            needs_review=False,
        )

        await copa_db.commit()
        _log_registration_review_event(
            "commit_succeeded",
            session_id=review_session.id,
            status="committed",
            extra={
                "actor_id": actor.get("user_id"),
                "players_created": created_players,
                "players_skipped": skipped_players,
                "updated_player_photos": updated_player_photos,
            },
        )

    return RedirectResponse(url=f"/team/{team.id}", status_code=303)


@app.post("/api/team/{team_id}/edit", response_class=JSONResponse)
async def edit_team(
    team_id: str,
    request: Request
):
    """Create a governed successor of a committed Team."""
    _ensure_team_player_mutation_access(request)
    try:
        form_data = await request.form()
        mutation_request_id = UUID(
            str(form_data.get("mutation_request_id") or "")
        )
        updates = {
            field: (str(form_data.get(field) or "").strip() or None)
            for field in TEAM_EDIT_FIELDS
            if field in form_data
        }
        if not updates.get("name"):
            raise _regs07_error(
                "POSTCOMMIT_TEAM_NAME_REQUIRED",
                "El nombre del equipo no puede quedar vacío.",
                status_code=400,
            )
        return await _execute_regs07_mutation(
            request=request,
            entity_type="TEAM",
            entity_id=UUID(team_id),
            mutation_type="EDIT_TEAM",
            updates=updates,
            mutation_reason=str(form_data.get("mutation_reason") or ""),
            mutation_request_id=mutation_request_id,
            expected_revision=_regs07_expected_revision(form_data),
        )
    except ValueError as exc:
        raise _regs07_error(
            "POSTCOMMIT_REQUEST_INVALID",
            "El identificador del equipo o de la solicitud no es válido.",
            status_code=400,
        ) from exc
    except HTTPException:
        raise
    except DBAPIError as exc:
        _raise_regs07_write_error(exc, "Error updating team")
    except Exception:
        _raise_dashboard_internal_error("Error updating team")


@app.post("/api/player/{player_id}/edit", response_class=JSONResponse)
async def edit_player(
    player_id: str,
    request: Request
):
    """Create a governed successor of a committed Player."""
    _ensure_team_player_mutation_access(request)
    try:
        form_data = await request.form()
        mutation_request_id = UUID(
            str(form_data.get("mutation_request_id") or "")
        )
        first_name = str(form_data.get("first_name") or "").strip()
        last_name = str(form_data.get("last_name") or "").strip()
        if not first_name or not last_name:
            raise _regs07_error(
                "POSTCOMMIT_PLAYER_NAME_REQUIRED",
                "Nombre y apellidos no pueden quedar vacíos.",
                status_code=400,
            )
        raw_birth_date = str(form_data.get("birth_date") or "").strip()
        updates: Dict[str, Any] = {
            "first_name": first_name,
            "last_name": last_name,
            "birth_date": (
                datetime.strptime(raw_birth_date, "%Y-%m-%d").date()
                if raw_birth_date
                else None
            ),
            "curp": (
                str(form_data.get("curp") or "").strip().upper() or None
            ),
            "email": (
                str(form_data.get("email") or "").strip().lower() or None
            ),
        }
        return await _execute_regs07_mutation(
            request=request,
            entity_type="PLAYER",
            entity_id=UUID(player_id),
            mutation_type="EDIT_PLAYER",
            updates=updates,
            mutation_reason=str(form_data.get("mutation_reason") or ""),
            mutation_request_id=mutation_request_id,
            expected_revision=_regs07_expected_revision(form_data),
        )
    except ValueError as exc:
        raise _regs07_error(
            "POSTCOMMIT_REQUEST_INVALID",
            "El identificador o la fecha de nacimiento no es válido.",
            status_code=400,
        ) from exc
    except HTTPException:
        raise
    except DBAPIError as exc:
        _raise_regs07_write_error(exc, "Error updating player")
    except Exception:
        _raise_dashboard_internal_error("Error updating player")


@app.post("/api/player/{player_id}/verify", response_class=JSONResponse)
async def verify_player(player_id: str, request: Request):
    """Create a governed human-verification successor."""
    _ensure_team_player_mutation_access(request)
    try:
        form_data = await request.form()
        mutation_request_id = UUID(
            str(form_data.get("mutation_request_id") or "")
        )
        reason = str(
            form_data.get("mutation_reason")
            or "Verificación humana contra la evidencia registral"
        )
        return await _execute_regs07_mutation(
            request=request,
            entity_type="PLAYER",
            entity_id=UUID(player_id),
            mutation_type="VERIFY_PLAYER",
            updates={
                "verified_by_human": True,
                "needs_review": False,
                "verification_notes": reason,
            },
            mutation_reason=reason,
            mutation_request_id=mutation_request_id,
            expected_revision=_regs07_expected_revision(form_data),
        )
    except ValueError as exc:
        raise _regs07_error(
            "POSTCOMMIT_REQUEST_INVALID",
            "El identificador del jugador o de la solicitud no es válido.",
            status_code=400,
        ) from exc
    except HTTPException:
        raise
    except DBAPIError as exc:
        _raise_regs07_write_error(exc, "Error verifying player")
    except Exception:
        _raise_dashboard_internal_error("Error verifying player")


@app.delete("/api/player/{player_id}", response_class=JSONResponse)
async def delete_player(player_id: str, request: Request):
    """Physical deletion is outside REG-S07 authority."""
    _ensure_team_player_mutation_access(request)
    raise _regs07_error(
        "POSTCOMMIT_DELETE_DENIED",
        "REG-S07 no permite borrar físicamente jugadores comprometidos.",
        status_code=409,
        extra={"entity_id": player_id},
    )


@app.delete("/api/team/{team_id}", response_class=JSONResponse)
async def delete_team(team_id: str, request: Request):
    """Physical deletion is outside REG-S07 authority."""
    _ensure_team_player_mutation_access(request)
    raise _regs07_error(
        "POSTCOMMIT_DELETE_DENIED",
        "REG-S07 no permite borrar físicamente equipos comprometidos.",
        status_code=409,
        extra={"entity_id": team_id},
    )


_staff_batch_routes = register_staff_batch_routes(
    app,
    templates=templates,
    ensure_access=_ensure_registration_review_access,
    actor_from_request=_review_session_actor,
    refresh_actor=_refresh_review_actor,
    session_factory=async_session_maker,
    client_resolver=lambda request: getattr(
        request.app.state, "ctt_batch_review_client", None
    ),
    expected_origin="https://sam.chat",
)


_staff_review_routes = register_staff_review_routes(
    app,
    ensure_access=_ensure_registration_review_access,
    actor_from_request=_review_session_actor,
    refresh_actor=_refresh_review_actor,
    session_factory=async_session_maker,
    client_resolver=lambda request: getattr(
        request.app.state, "ctt_staff_review_client", None
    ),
    expected_origin="https://sam.chat",
)


@app.get(
    "/api/registration-review-batches/sessions/{session_id}/assets/{asset_id}",
    include_in_schema=False,
)
async def serve_batch_review_asset(request: Request, session_id: UUID, asset_id: UUID):
    """Proxy source bytes only after fresh account and private membership checks."""
    client, account, _ = await _staff_batch_routes._catalog_context(request)
    raw = await _staff_batch_routes._call(
        client, "source_asset", account, session_id, asset_id
    )
    if (
        type(raw) is not bytes
        or not raw.startswith(b"\x89PNG\r\n\x1a\n")
        or not 0 < len(raw) <= 24 * 1024 * 1024
    ):
        raise HTTPException(status_code=503, detail="Source unavailable")
    return Response(
        raw,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store, private",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


async def _protected_staff_review_context(request: Request, session_id: str) -> dict:
    """Render a closed state when the protected service is not configured."""
    try:
        return await _staff_review_routes.view_context(request, session_id)
    except HTTPException as error:
        if error.status_code in {401, 403}:
            raise
        return {
            "staff_review_csrf": request.session.get("ctt_staff_review_csrf", ""),
            "staff_review_view": {
                "session_id": session_id, "proposal_id": None,
                "state": "unavailable", "team": {}, "players": [],
                "staff": [], "pages": [], "ready_to_approve": False,
                "passkey": {"status": "not_enrolled"},
                "blockers": [{
                    "code": "REVIEW_UNAVAILABLE",
                    "message": "La revisión protegida no está disponible. No se puede aprobar la captura.",
                }],
            },
        }


if __name__ == "__main__":
    print("=" * 60)
    print("🏆 Copa Telmex - Web Dashboard")
    print("=" * 60)
    print()
    print("📊 Starting web server...")
    print("🌐 Open your browser to: http://localhost:8000")
    print()
    print("Press Ctrl+C to stop")
    print()

    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
