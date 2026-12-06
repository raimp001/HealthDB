"""
HealthDB API - FastAPI Backend
Main application entry point with real database integration
"""
from fastapi import FastAPI, HTTPException, Depends, status, Query, BackgroundTasks, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field, ConfigDict
from typing import Optional, List, Dict, Any, Literal
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal
from uuid import UUID
import uuid
import os
import csv
import hashlib
import hmac
import io
import json
import secrets
from jose import jwt
from jose.exceptions import ExpiredSignatureError, JWTError
import re
import logging

# Configure audit logger
audit_logger = logging.getLogger("healthdb.audit")
audit_logger.setLevel(logging.INFO)

# Password hashing: PBKDF2-HMAC-SHA256 via stdlib (no native dependencies).
# Legacy bcrypt hashes from earlier deployments are verified via the bcrypt
# library when available and upgraded to PBKDF2 on successful login.
PBKDF2_ITERATIONS = 600_000

from sqlalchemy.orm import Session

from sqlalchemy import text, func, or_, inspect
from .database import get_db, init_db, engine, SessionLocal
from .models import (
    Base, User, PatientProfile, Consent, ConsentTemplate,
    CancerDiagnosis, Treatment, DataProduct, DataAccessLog, ResearchCohort,
    MedicalRecordConnection, ExtractedMedicalData, RewardsTransaction,
    Study, RegulatorySubmission, ExtractionJob, EMRConnection, Institution,
    StudyCollaborator, StudyDocument, StudyComment, DiseaseVariableSet,
    StudyEnrollment, ContactSubmission, DataRelease, CohortQueryLog, StudyResult, ResearchEvidence,
    ReleaseReview
)
from .repositories import (
    UserRepository, PatientRepository, ClinicalDataRepository,
    CohortRepository, DataProductRepository, DataAccessLogRepository
)
from .deidentification import deidentify_record, find_residual_identifiers
from .disclosure_guidance import advise
from .disclosure_risk import assess_records, enforceable_sensitive_attributes
from . import provenance as provenance_module
from .release_differencing import find_collision, subject_digest
from .release_integrity import verify_content
from .release_manifest import (build_manifest, criteria_digest, digest,
                               manifest_digest, verify_manifest)
from .fhir_ingest import parse_fhir_bundle
from .ingest_validation import describe_rejections, partition as partition_records
from .record_quality import assess as assess_quality, describe_gaps, score as quality_score
from .study_scope import describe_change, scope_digest, scope_of
from .cohort_query import CohortCriteria, matching_patient_ids, payload
from .query_budget import find_differencing_risk, prune_history, recent_history
from .demo import router as demo_router

# Initialize FastAPI app
app = FastAPI(
    title="HealthDB API",
    description="Synthetic-data oncology research workflow pilot API",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url="/api/openapi.json",
)
app.include_router(demo_router)


@app.get('/api/docs', include_in_schema=False)
@app.get('/api/redoc', include_in_schema=False)
def api_documentation():
    # Same-origin documentation works under the site's CSP without CDN scripts.
    return RedirectResponse('/developers')

# CORS configuration - restrict methods and headers
allowed_origins = [
    "https://www.healthdb.ai",
    "https://healthdb.ai",
]
if os.environ.get("ENVIRONMENT", "development") != "production":
    allowed_origins.extend(["http://localhost:3000", "http://localhost:5173"])

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    allow_headers=["Authorization", "Content-Type"],
)


# Audit logging middleware
@app.middleware("http")
async def audit_log_middleware(request: Request, call_next):
    """Log security-relevant API requests for pilot troubleshooting."""
    start_time = datetime.utcnow()
    response = await call_next(request)
    duration_ms = (datetime.utcnow() - start_time).total_seconds() * 1000

    # Log PHI-accessing endpoints
    path = request.url.path
    if any(segment in path for segment in ["/patient", "/cohort", "/clinical", "/data"]):
        audit_logger.info(
            f"AUDIT: method={request.method} path={path} "
            f"status={response.status_code} duration_ms={duration_ms:.0f} "
            f"ip={request.client.host if request.client else 'unknown'}"
        )

    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Log unhandled errors with traceback and return a diagnosable but
    sanitized response (exception class name only, never the message)."""
    audit_logger.error(
        f"Unhandled error on {request.method} {request.url.path}", exc_info=exc
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "error_type": type(exc).__name__},
    )


# Security
security = HTTPBearer(auto_error=False)
JWT_SECRET = os.environ.get("JWT_SECRET", "")
JWT_ALGORITHM = "HS256"

# HHS-style small-cell suppression; groups with fewer distinct patients are
# hidden to prevent re-identification. Lower via env for demos/small datasets.
MIN_AGGREGATE_CELL_SIZE = int(os.environ.get("MIN_AGGREGATE_CELL_SIZE", "11"))

# Minimum equivalence-class size an extract must reach before it is released.
# Removing direct identifiers does not stop a row that is unique on its year,
# sex and diagnosis from being linked to a person, so every export is measured
# and blocked below this floor. Defaults to the aggregate suppression floor.
MIN_EXPORT_K = int(os.environ.get("MIN_EXPORT_K", str(MIN_AGGREGATE_CELL_SIZE)))

# Minimum distinct values a sensitive attribute must take within an
# equivalence class. k hides which row is you; it does nothing about what the
# row says. A class of twelve subjects who are all deceased satisfies any k,
# and tells anyone who can place a person in that cohort that they died.
#
# 2 is a floor, not a guarantee. A class of twelve with eleven deceased and
# one alive satisfies l=2 and is still nearly certain — that skew is what
# t-closeness addresses, and this does not measure it. Stated here so the
# number is not mistaken for more than it is.
MIN_EXPORT_L = int(os.environ.get("MIN_EXPORT_L", "2"))


def env_flag(name: str, default: bool = False) -> bool:
    """Read an opt-in feature flag from the environment.

    Sensitive pilot workflows stay closed unless a deployer deliberately
    enables them. This avoids a missing environment variable silently opening
    registration or record intake in production.
    """
    fallback = "true" if default else "false"
    return os.environ.get(name, fallback).strip().lower() in {"1", "true", "yes", "on"}


SELF_SERVICE_REGISTRATION_ENABLED = env_flag("ENABLE_SELF_SERVICE_REGISTRATION")
SYNTHETIC_FHIR_UPLOADS_ENABLED = env_flag("ENABLE_SYNTHETIC_FHIR_UPLOADS")
DATA_MARKETPLACE_ENABLED = env_flag("ENABLE_DATA_MARKETPLACE")
PATIENT_STUDY_ENROLLMENT_ENABLED = env_flag("ENABLE_PATIENT_STUDY_ENROLLMENT")

# Validate JWT secret at import time - must be set in production
if not JWT_SECRET:
    if os.environ.get("ENVIRONMENT", "development") == "production":
        raise RuntimeError("JWT_SECRET environment variable must be set in production")
    else:
        JWT_SECRET = "dev-only-insecure-key-not-for-production"


# ============== Startup Events ==============

# Additive schema changes that Base.metadata.create_all cannot apply to
# pre-existing tables (it only creates missing tables, never missing columns).
# Each statement is safe to re-run; failures (column already exists, SQLite
# not supporting DROP NOT NULL, etc.) are ignored.
SCHEMA_SYNC_STATEMENTS = [
    "ALTER TABLE studies ADD COLUMN is_recruiting BOOLEAN DEFAULT FALSE",
    "ALTER TABLE studies ADD COLUMN eligibility_summary TEXT",
    "ALTER TABLE regulatory_submissions ALTER COLUMN study_id DROP NOT NULL",
    "ALTER TABLE extraction_jobs ADD COLUMN result_csv TEXT",
    "ALTER TABLE extraction_jobs ADD COLUMN selected_variables JSON",
    # No DEFAULT, like its neighbours: this runs at import on every cold
    # start, and a default can turn a metadata change into a table rewrite
    # on the table that holds whole CSV extracts. A missing value is read
    # as "include the year" where the job is processed.
    "ALTER TABLE extraction_jobs ADD COLUMN include_year BOOLEAN",
    "ALTER TABLE extraction_jobs ADD COLUMN source_patient_ids JSON",
    "ALTER TABLE extraction_jobs ADD COLUMN source_record_ids JSON",
    # Safe Harbor: destination column for the year-only clinical date.
    # migrate_truncate_original_dates() backfills it and then destroys the
    # month/day values; this statement only creates the column.
    "ALTER TABLE extracted_medical_data ADD COLUMN original_year INTEGER",
    "ALTER TABLE extraction_jobs ADD COLUMN disclosure_risk JSON",
    "ALTER TABLE extracted_medical_data ADD COLUMN provenance JSON",
    "ALTER TABLE regulatory_submissions ADD COLUMN approved_cohort_digest VARCHAR(64)",
    "ALTER TABLE study_enrollments ADD COLUMN consented_scope_digest VARCHAR(64)",
    "ALTER TABLE study_enrollments ADD COLUMN consented_scope JSON",
    "ALTER TABLE study_enrollments ADD COLUMN reconsented_at TIMESTAMP",
    "ALTER TABLE study_results ADD COLUMN release_id VARCHAR(36)",
    "ALTER TABLE users ADD COLUMN researcher_approved_at TIMESTAMP",
    "ALTER TABLE users ADD COLUMN researcher_approved_by VARCHAR(36)",
]

# Local development fixtures ONLY. These are deliberately fictional: seeding
# real organisation names created rows indistinguishable from verified
# partners. A real institution must be onboarded through an audited process,
# never by a startup seeder.
SAMPLE_INSTITUTIONS = [
    {"name": "Sample Academic Medical Center (demo)", "type": "Academic Medical Center", "city": "Springfield", "state": "OR", "country": "USA", "emr_system": "Epic"},
    {"name": "Sample Comprehensive Cancer Center (demo)", "type": "Comprehensive Cancer Center", "city": "Rivertown", "state": "WA", "country": "USA", "emr_system": "Cerner"},
]


PLACEHOLDER_INSTITUTION_NAMES = frozenset({
    "Stanford Cancer Center", "Mayo Clinic", "MD Anderson Cancer Center",
    "Memorial Sloan Kettering", "Dana-Farber Cancer Institute",
    "Fred Hutchinson Cancer Center", "Cleveland Clinic",
    "Johns Hopkins Hospital", "OHSU Knight Cancer Institute",
    "Emory Winship Cancer Institute", "UCSF Helen Diller Cancer Center",
})


PILOT_CONSENT_TEMPLATE_NAME = "Synthetic Research Workflow"

PILOT_CONSENT_TEMPLATE = {
    "name": PILOT_CONSENT_TEMPLATE_NAME,
    "description": "Review the consent workflow using synthetic records only",
    "consent_type": "research_data_sharing",
    "version": "1.0",
    "content": """
# Synthetic Research Workflow Acknowledgement

This screen is a product simulation for invited pilot users. It is not a
research consent form and does not authorize HealthDB to collect, store, or
disclose real health information.

## Pilot boundary
- Use fictional or generated records only
- Do not enter protected health information or identifying details
- No dataset is released and no research enrollment occurs

Acknowledging this screen records a test event so the workflow can be
evaluated. HealthDB does not pay for data and offers no points, gift cards,
or redemption of any kind.
""",
    "data_categories": ["demographics", "diagnosis", "treatment", "lab_results", "outcomes"],
    "duration_months": None,
}


def effective_consent_type(template_type: str) -> str:
    """What signing this template will actually record on this deployment.

    Where the synthetic pilot is open it records the template's own type,
    which cohort queries read. Where it is closed it records a prototype
    acknowledgement that nothing treats as authorisation.

    Both the listing and the signing endpoint go through here, so the type a
    patient is shown can never differ from the type they get.
    """
    return template_type if SYNTHETIC_FHIR_UPLOADS_ENABLED else "prototype_acknowledgement"


def ensure_consent_template(session_factory=None) -> bool:
    """Make sure there is something for a patient to read and acknowledge.

    Without this the patient portal is a dead end on a fresh deployment: an
    account can be created, and then there is nothing to do with it — no
    acknowledgement, so no consent, so no records, so no cohort ever contains
    them. Production shipped in exactly that state.

    It used to be created lazily by the GET that lists templates, which meant
    an unauthenticated read wrote to the database and two cold starts could
    insert it twice. Creating it at initialisation instead makes the read
    read-only and the row single.

    Idempotent and never fatal, for the same reason everything else at import
    time is: an exception here would take down every request on the instance.
    """
    try:
        session = (session_factory or SessionLocal)()
        try:
            exists = session.query(ConsentTemplate).filter(
                ConsentTemplate.name == PILOT_CONSENT_TEMPLATE_NAME
            ).count()
            if exists:
                return False
            session.add(ConsentTemplate(**PILOT_CONSENT_TEMPLATE))
            session.commit()
            return True
        finally:
            session.close()
    except Exception:
        audit_logger.warning("Consent template seeding failed", exc_info=True)
        return False


def promote_bootstrap_admin(session_factory=None) -> bool:
    """Give one already-registered account the admin role, from configuration.

    Every admin route — approving researchers, running the invariant checks,
    reviewing study evidence — requires a user whose role is admin. Roles are
    granted by `manage.py grant-role`, which needs a database URL, and the
    registration endpoint deliberately refuses to mint privileged accounts.
    So on a hosted deployment there was no way to create the first admin, and
    the entire operator surface was unreachable. Researchers could not be
    approved at all, which quietly killed the whole research half of the
    product.

    Setting BOOTSTRAP_ADMIN_EMAIL to an address that has already registered
    promotes it. Deliberately narrow:

    * **It never creates an account.** The person registers normally first and
      chooses their own password. This grants a role; it does not mint an
      identity.
    * **Registration does not verify the mailbox.** Whoever registers the
      address first owns that account, so the order matters: the owner
      registers, and only then is the variable set. Addresses are unique, so
      once the owner holds it nobody else can claim it. Setting the variable
      first, while registration is open, would hand admin to whoever got
      there first.
    * **It never demotes.** Unsetting the variable does not remove the role —
      taking admin away is a decision someone should make explicitly, not a
      side effect of an environment change.
    * **It is idempotent and never fatal.** This runs at import, once per cold
      start, and an exception here would take down every request on the
      instance. A failure to promote is logged and the app serves.

    `session_factory` defaults to the application's own; it is a parameter so
    this can be exercised against a disposable database rather than only
    against whatever DATABASE_URL happens to point at.

    Returns True when a promotion actually happened.
    """
    email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    if not email:
        return False
    try:
        session = (session_factory or SessionLocal)()
        try:
            user = session.query(User).filter(func.lower(User.email) == email).first()
            if not user:
                audit_logger.warning(
                    "BOOTSTRAP_ADMIN_EMAIL is set but no such account exists. "
                    "Register that address first, then redeploy."
                )
                return False
            if user.user_type == "admin":
                return False
            user.user_type = "admin"
            user.is_verified = True
            session.commit()
            audit_logger.warning(f"AUDIT: bootstrap_admin_promoted user={user.id}")
            return True
        finally:
            session.close()
    except Exception:
        audit_logger.warning("Bootstrap admin promotion failed", exc_info=True)
        return False


def releasability_preview(records, matching, criteria=None) -> tuple:
    """Would an extract from this cohort clear the disclosure gate?

    Answered while the researcher is still designing, because the alternative
    is what the pipeline used to do to them: design a cohort, build a study
    around it, obtain IRB approval, negotiate and sign a data-use agreement,
    request the extract — and only then be told it cannot be released because
    two participants are unique on their combination of year and diagnosis.
    Months, to learn something knowable on day one.

    Returns (releasable, note). The note names the lever to pull; it never
    names a patient or a group.

    **No numbers.** Not k, not class sizes, not how many subjects are at
    risk. A researcher can already obtain those from a real extract attempt,
    but that path is gated behind IRB approval and a signed DUA, and this one
    is not. Reporting the verdict removes a pointless delay; reporting the
    measurements would widen who can count small groups, which is the exact
    thing the gate exists to stop.
    """
    if not matching:
        return None, None

    rows = []
    for record in records:
        patient_id = str(record.patient_id)
        if patient_id not in matching:
            continue
        rows.append({
            "subject_id": patient_id,
            "data_category": record.data_category,
            "original_year": record.original_year,
            "payload": payload(record),
        })
    if not rows:
        return None, None

    risk = assess_records(
        rows, threshold_k=MIN_EXPORT_K, threshold_l=MIN_EXPORT_L,
        sensitive_attributes=enforceable_sensitive_attributes(criteria),
        collapse_by_subject=True,
    )
    if risk.meets_threshold:
        return True, (
            "An extract from this cohort would pass the re-identification "
            "check. That is not an approval — an extract still needs an "
            "unexpired IRB approval and a signed DUA."
        )
    if risk.min_k < MIN_EXPORT_K:
        # Names the lever, carries no count. This path answers before any
        # study-level approval exists, so it reports a verdict rather than
        # measurements — but which field to change is not a count of anyone,
        # and withholding it is what made the old note unusable.
        lever = advise(rows, threshold_k=MIN_EXPORT_K, with_numbers=False,
                       collapse_by_subject=True)
        return False, (
            "An extract from this cohort would be blocked: some participants are "
            "unique, or nearly unique, on their combination of recorded values. "
            + lever +
            " Worth settling before you build a study around this cohort."
        )
    # Blocked on attribute disclosure, and the attribute is not named here.
    #
    # The extract path names it, because by then the requester holds an
    # unexpired IRB approval and a signed DUA for this cohort and still
    # receives no file. This path is open to any approved researcher with no
    # study-level approval at all, and "every participant matching these
    # criteria shares one value of X" is precisely the disclosure l-diversity
    # exists to withhold. Saying it here would give it away for free.
    return False, (
        "An extract from this cohort would be blocked: the participants are "
        "too alike on one of the recorded clinical values, so the group size "
        "alone would not hide it. Broadening the criteria usually resolves it. "
        "Worth settling before you build a study around this cohort."
    )


def servable_institutions(db):
    """Institutions this deployment is allowed to present as real.

    The seeded rows naming real hospitals are excluded here rather than only
    by the migration that deletes them. Deleting them needs a database
    credential and an operator at a terminal; not serving them needs neither,
    and the harm is entirely in the serving — a row nobody reads names nobody.

    This is not a substitute for `manage.py remove-placeholder-institutions`.
    The rows are still there, the self-audit still reports them, and they
    should still be deleted. This just stops the site claiming a relationship
    with Stanford in the meantime.
    """
    return db.query(Institution).filter(
        Institution.is_active == True,
        Institution.name.notin_(PLACEHOLDER_INSTITUTION_NAMES),
    )


def remove_placeholder_institutions(db) -> int:
    """Delete institution rows planted by an earlier seeder.

    These name real hospitals with no relationship to HealthDB, and
    GET /api/institutions is public, so they were served as though they were
    partner sites. Only rows nothing references are removed; one with a linked
    user or regulatory submission is kept and reported, because deleting it
    would lose a real association.

    Returns the number removed. Idempotent.
    """
    removed = 0
    for inst in db.query(Institution).filter(
        Institution.name.in_(PLACEHOLDER_INSTITUTION_NAMES)
    ).all():
        referenced = (
            db.query(User).filter(User.institution_id == inst.id).count()
            + db.query(RegulatorySubmission)
                .filter(RegulatorySubmission.institution_id == inst.id).count()
        )
        if referenced:
            print(f"Kept placeholder institution {inst.name!r}: {referenced} reference(s)")
            continue
        db.delete(inst)
        removed += 1
    if removed:
        db.commit()
    return removed


def migrate_truncate_original_dates(engine) -> None:
    """Remove month and day from previously stored clinical dates.

    extracted_medical_data.original_date stored a full DATE parsed from the
    uploaded FHIR resource, which contradicted the Safe Harbor language used
    elsewhere in the product. This backfills original_year from it, then
    destroys the month/day values.

    Each statement runs in its own transaction. PostgreSQL aborts the whole
    transaction on the first error, so the SQLite-flavoured backfill and its
    PostgreSQL fallback cannot share one: the fallback would fail with
    "current transaction is aborted" rather than doing its job. That is
    exactly what took the API down when this first shipped.

    Idempotent. Ordering matters: the year is copied before anything is
    destroyed, and the column is dropped only after its values are NULL, so an
    interrupted run cannot lose the year while leaving month/day behind.
    """
    try:
        columns = {c["name"] for c in inspect(engine).get_columns("extracted_medical_data")}
    except Exception:
        return
    if "original_date" not in columns:
        return  # already migrated

    # 1. Preserve the year. Separate transactions so a dialect mismatch on the
    #    first attempt does not poison the second.
    backfilled = False
    for statement in (
        "UPDATE extracted_medical_data "
        "SET original_year = CAST(strftime('%Y', original_date) AS INTEGER) "
        "WHERE original_year IS NULL AND original_date IS NOT NULL",
        "UPDATE extracted_medical_data "
        "SET original_year = EXTRACT(YEAR FROM original_date)::int "
        "WHERE original_year IS NULL AND original_date IS NOT NULL",
    ):
        try:
            with engine.begin() as conn:
                conn.execute(text(statement))
            backfilled = True
            break
        except Exception:
            continue

    if not backfilled:
        # Never destroy the source before the year is safely copied.
        print("original_date backfill failed; leaving the column untouched")
        return

    # 2. Destroy month/day. This is the step that satisfies the privacy
    #    requirement; the DROP below is cleanup.
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE extracted_medical_data SET original_date = NULL "
                "WHERE original_date IS NOT NULL"
            ))
    except Exception as exc:
        print(f"original_date could not be nulled: {exc}")
        return

    # 3. Drop the column. Needs SQLite >= 3.35; if it fails the values are
    #    already NULL, so no month/day survives either way.
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE extracted_medical_data DROP COLUMN original_date"))
    except Exception as exc:
        print(f"original_date nulled but not dropped: {exc}")


def initialize_database():
    """Create tables, apply additive schema sync, and seed defaults.
    Idempotent. Called at import time (serverless runtimes don't reliably
    run ASGI startup hooks) and again from the startup event."""
    # create_all inspects, then creates what is missing. Two cold starts
    # hitting a deploy that adds a table can both pass the inspection and
    # then race on CREATE TABLE; the loser raises. Because this runs at
    # import, an exception here takes down every request on the instance,
    # which is how the last outage presented. The loser's tables exist by
    # definition, so losing the race is not a failure worth dying for.
    try:
        Base.metadata.create_all(bind=engine)
    except Exception:
        audit_logger.warning(
            "create_all did not complete; another instance may have won the "
            "race. Continuing and checking what actually exists.", exc_info=True
        )

    # Swallowing the error above would hide a genuinely missing table, so say
    # which ones are absent. One metadata read, and never fatal: a request that
    # needs a missing table will fail on its own terms with a real error,
    # which is more useful than the whole instance refusing to boot.
    try:
        present = set(inspect(engine).get_table_names())
        missing = sorted(set(Base.metadata.tables) - present)
        if missing:
            audit_logger.error(f"Schema incomplete; tables missing: {missing}")
    except Exception:
        audit_logger.warning("Could not verify the schema", exc_info=True)

    for statement in SCHEMA_SYNC_STATEMENTS:
        try:
            with engine.begin() as conn:
                conn.execute(text(statement))
        except Exception:
            pass

    # migrate_truncate_original_dates() and remove_placeholder_institutions()
    # are NOT called here. Both take locks (ALTER TABLE ... DROP COLUMN, and
    # row deletes) and this function runs at import time, once per cold start.
    # Under concurrent cold starts they contended on the same table until the
    # serverless function timed out, which surfaced as
    # FUNCTION_INVOCATION_FAILED on every request. A destructive migration
    # also deserves a deliberate operator decision rather than firing on any
    # boot. Run them from the CLI:
    #     python -m api.manage migrate-dates
    #     python -m api.manage remove-placeholder-institutions

    ensure_consent_template()
    promote_bootstrap_admin()

    # Clean up any placeholder/mock data products (no real patient data)
    db = next(get_db())
    try:
        # Remove data products with 0 patients (placeholder data)
        deleted = db.query(DataProduct).filter(DataProduct.patient_count == 0).delete()
        if deleted > 0:
            print(f"Removed {deleted} placeholder data products")
            db.commit()

        # Sample institutions are development conveniences only. Production
        # starts empty so nothing can be mistaken for a real partner site.
        is_production = os.environ.get("ENVIRONMENT", "development") == "production"
        if not is_production and db.query(Institution).count() == 0:
            for inst in SAMPLE_INSTITUTIONS:
                db.add(Institution(**inst))
            db.commit()
    except Exception as e:
        print(f"Cleanup note: {e}")
        db.rollback()
    finally:
        db.close()


try:
    initialize_database()
except Exception as e:
    # Never block module import on DB availability; the startup event retries
    print(f"Database initialization deferred: {e}")


@app.on_event("startup")
async def startup_event():
    """Initialize the database on startup, without making it a condition of serving.

    This retry used to be unguarded, while the identical call at import was
    wrapped. The guard was on the path that did not need it and missing from
    the one that did: when initialization raised here, FastAPI's startup
    failed, the app refused to serve, and *every* route died at the platform
    level as FUNCTION_INVOCATION_FAILED — including routes that never touch
    the database.

    That is the worst available failure mode for two reasons. It converts a
    database problem into a total outage, and it discards the diagnosis:
    /api/health is written to catch a failed database probe and answer 503
    "degraded" with the reason, and none of that can run if the app will not
    start. An opaque platform error is what an operator sees instead.

    So a failure here is logged and the app serves. A database that is
    unreachable then shows up as a degraded health check, which is a fact
    someone can act on.
    """
    try:
        initialize_database()
    except Exception as exc:
        audit_logger.exception("Database initialization failed at startup")
        print(f"Database initialization failed at startup: {exc}")


# ============== Pydantic Models ==============

class UserBase(BaseModel):
    email: EmailStr
    name: str
    organization: Optional[str] = None

class UserCreate(UserBase):
    password: str
    # Strict enum: self-service signup can only ever create these two roles.
    # Anything else (admin, institution) is rejected by validation with a 422.
    user_type: Literal["patient", "researcher"] = "researcher"

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class UserResponse(BaseModel):
    id: str
    email: str
    name: str
    organization: Optional[str]
    user_type: str
    created_at: datetime
    is_verified: bool

    class Config:
        from_attributes = True

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse

class PatientProfileResponse(BaseModel):
    id: str
    points_balance: int
    total_points_earned: int
    engagement_level: str
    consents_active: int
    studies_contributing: int
    data_accesses: int

class ConsentRequest(BaseModel):
    consent_type: str
    consent_options: Dict[str, bool]
    signature: str

class ConsentResponse(BaseModel):
    id: str
    consent_type: str
    status: str
    signed_date: Optional[datetime]
    expires_at: Optional[datetime]

class RewardResponse(BaseModel):
    date: str
    activity: str
    points: int

class DataProductSummary(BaseModel):
    id: str
    name: str
    description: Optional[str]
    cancer_types: List[str]
    patient_count: int
    completeness_score: float
    price_from: float
    is_featured: bool

class DataProductDetail(DataProductSummary):
    data_categories: List[str]
    record_count: int
    date_range_start: Optional[date]
    date_range_end: Optional[date]
    pricing_tiers: Dict[str, float]
    category: Optional[str]

class CohortResult(BaseModel):
    cohort_id: Optional[str] = None
    patient_count: int
    data_points: int
    diagnosis_count: int
    treatment_count: int
    molecular_count: int
    available_institutions: List[str] = []
    data_completeness: float = 0.0
    min_cell_size: int = 0
    suppressed: bool = False
    # Why a count was withheld. Present only when suppressed, so a researcher
    # can tell "too few patients" from "too close to your last query" and act
    # on it instead of guessing.
    suppression_reason: Optional[str] = None
    # Whether an extract drawn from this cohort could be released, answered
    # now rather than after an IRB approval and a signed DUA. Deliberately a
    # verdict and guidance, never a number — see releasability_preview().
    releasable: Optional[bool] = None
    releasability_note: Optional[str] = None

class SaveCohortRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=255)
    description: Optional[str] = None
    criteria: CohortCriteria

class ContactRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    organization: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=10, max_length=4000)
    interest_type: str = Field(min_length=1, max_length=80)


# ============== Study & Regulatory Models ==============

class CreateStudyRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=255)
    description: Optional[str] = None
    cohort_id: Optional[str] = None
    principal_investigator: Optional[str] = None
    selected_variables: Optional[List[str]] = None
    is_recruiting: bool = False
    eligibility_summary: Optional[str] = None

class StudyResponse(BaseModel):
    id: str
    name: str
    description: Optional[str]
    status: str
    patient_count: Optional[int]
    created_at: datetime
    regulatory_status: Dict[str, str]
    is_recruiting: bool = False
    eligibility_summary: Optional[str] = None
    enrolled_count: int = 0

class UpdateRecruitingRequest(BaseModel):
    is_recruiting: bool
    eligibility_summary: Optional[str] = None

class AvailableStudyResponse(BaseModel):
    id: str
    name: str
    description: Optional[str]
    eligibility_summary: Optional[str]
    principal_investigator: Optional[str]
    enrolled_count: int
    already_enrolled: bool
    created_at: datetime

class StudyEnrollmentResponse(BaseModel):
    id: str
    study_id: str
    study_name: str
    status: str
    enrolled_at: Optional[datetime]
    withdrawn_at: Optional[datetime]

class StudyParticipantResponse(BaseModel):
    id: str
    patient_ref: str
    status: str
    enrolled_at: Optional[datetime]

class RegulatorySubmissionResponse(BaseModel):
    id: str
    document_type: str
    status: str
    protocol_number: Optional[str]
    institution_name: Optional[str]
    submitted_at: Optional[datetime]
    approved_at: Optional[datetime]
    expires_at: Optional[datetime]

class CreateRegulatoryRequest(BaseModel):
    study_id: str
    document_type: str  # irb_protocol, dua, reliance_agreement
    institution_id: Optional[str] = None

class AddStudySiteRequest(BaseModel):
    institution_id: str

class StudySiteResponse(BaseModel):
    institution_id: str
    institution_name: str
    city: Optional[str]
    state: Optional[str]
    documents: List[RegulatorySubmissionResponse]

class CollaborationResponse(BaseModel):
    study_id: str
    study_name: str
    description: Optional[str]
    pi_name: Optional[str]
    pi_organization: Optional[str]
    my_role: str
    status: str
    site_count: int
    accepted_at: Optional[datetime]

class StudyResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=3, max_length=255)
    # Long enough to be a real explanation. A one-line summary returned to
    # someone who gave years of their medical history is not a result.
    plain_language_summary: str = Field(min_length=120, max_length=5000)
    citation: Optional[str] = Field(default=None, max_length=500)
    # Which extract this finding came from. Optional, because a study may
    # publish something that did not come from a HealthDB release at all —
    # but when it is omitted the platform says so rather than implying a link
    # it cannot show.
    release_id: Optional[str] = Field(default=None, max_length=36)


class ExtractionJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    study_id: str
    variables: List[str] = Field(min_length=1, max_length=200)
    output_format: Literal["csv"] = "csv"
    deidentification_level: Literal["limited_dataset"] = "limited_dataset"
    # The clinical year is in the file by default, because most oncology
    # questions need it. It is also a quasi-identifier, and often the one
    # thing standing between a cohort and release: a single subject recorded
    # in an unusual year is alone in their equivalence class, and the extract
    # is refused for a column the study may not even have needed.
    #
    # Default true, so nothing is quietly dropped from anyone's export. What
    # this adds is the ability to say no — a lever the disclosure message can
    # now point at, instead of "drop identifying variables" with no object.
    include_year: bool = True

class ExtractionJobResponse(BaseModel):
    id: str
    job_name: str
    status: str
    patient_count: Optional[int]
    variable_count: Optional[int]
    output_format: str
    estimated_completion: Optional[datetime]
    download_url: Optional[str]
    created_at: datetime

class EMRConnectionResponse(BaseModel):
    id: str
    institution_name: str
    emr_vendor: str
    status: str
    last_sync: Optional[datetime]
    patient_count: int
    data_completeness_score: float


# ============== Consent & Medical Records Models ==============

class ConsentTemplateResponse(BaseModel):
    id: str
    name: str
    description: Optional[str]
    consent_type: str
    version: str
    content: str
    data_categories: List[str]
    duration_months: Optional[int]

class SignConsentRequest(BaseModel):
    template_id: str
    signature: str  # Base64 encoded signature or typed name
    consent_options: Dict[str, bool]  # Granular consent choices

class FHIRUploadRequest(BaseModel):
    bundle: Dict[str, Any]
    source_name: Optional[str] = "Uploaded FHIR Records"

class MedicalConnectionResponse(BaseModel):
    id: str
    source_type: str
    source_name: str
    connection_status: str
    last_sync: Optional[datetime]
    records_synced: int
    created_at: datetime

class ExtractedDataResponse(BaseModel):
    id: str
    data_category: str
    data_type: Optional[str]
    extracted_date: datetime
    original_year: Optional[int]
    # Completeness, measured from the record itself. Not a judgement about
    # whether the values are correct — nothing here verifies that.
    data_quality_score: Optional[float]
    # The basis for that number, in a sentence. A score nobody can take apart
    # is a rumour, so the portal shows this instead of a bare percentage.
    completeness: Optional[str] = None
    # What this record does not say, named the way a person would say it, so
    # a gap is something a contributor can act on rather than be graded by.
    missing_fields: List[str] = []
    summary: Dict[str, Any]  # De-identified summary for patient view
    # Where this record came from, in one plain sentence. Control over data
    # you cannot trace is not really control.
    origin: Optional[str] = None

class PatientDataSummary(BaseModel):
    total_records: int
    categories: Dict[str, int]
    last_sync: Optional[datetime]
    # What the completeness number is made of. A bare percentage beside
    # someone's medical history reads as a grade on them.
    completeness_basis: Optional[str] = None
    completeness_score: float
    connections: List[MedicalConnectionResponse]


# ============== Helper Functions ==============

def create_token(user_id: str, user_type: str) -> str:
    """Create JWT token"""
    payload = {
        "sub": str(user_id),
        "type": user_type,
        "exp": datetime.utcnow() + timedelta(hours=4),
        "iat": datetime.utcnow(),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)) -> Optional[Dict]:
    """Verify JWT token"""
    if not credentials:
        return None
    try:
        payload = jwt.decode(credentials.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if not payload.get("sub") or not payload.get("exp"):
            raise JWTError("Missing required claims")
        try:
            UUID(payload["sub"])
        except (ValueError, TypeError, AttributeError):
            raise JWTError("Invalid subject")
        return payload
    except ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except JWTError:
        # Base class for every jose decode failure (malformed, bad signature,
        # bad claims). Without this an invalid token raised an unhandled 500,
        # which also stripped CORS headers and surfaced as a browser CORS error.
        raise HTTPException(status_code=401, detail="Invalid token")


def require_auth(credentials: HTTPAuthorizationCredentials = Depends(security)) -> Dict:
    """Require authentication"""
    if not credentials:
        raise HTTPException(status_code=401, detail="Authentication required")
    return verify_token(credentials)


def require_role(*allowed_roles: str):
    """Role-based access control dependency factory.

    The authoritative role is the one stored on the user row, NOT the "type"
    claim in the JWT. A token is proof of identity only; it is never trusted
    to assert privilege. This also means any token minted before this check
    existed cannot escalate: the database is consulted on every request.
    """
    def _check_role(
        token_data: Dict = Depends(require_auth),
        db: Session = Depends(get_db),
    ) -> Dict:
        user = db.query(User).filter(User.id == token_data.get("sub")).first()
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="User not found or inactive")

        if user.user_type not in allowed_roles:
            raise HTTPException(
                status_code=403,
                detail=f"Access denied. Required role: {', '.join(allowed_roles)}"
            )

        # Hand downstream handlers the verified role, not the claimed one.
        return {**token_data, "type": user.user_type, "sub": str(user.id)}
    return _check_role


def current_user(
    token_data: Dict = Depends(require_auth),
    db: Session = Depends(get_db),
) -> User:
    """The single database-backed dependency for every protected endpoint.

    Requires a token that resolves to a user row that still exists and is
    still active. Bare require_auth validates only the JWT signature, so a
    token belonging to a deleted or deactivated account stayed usable until
    it expired. A token proves identity; the database decides privilege.
    """
    user = db.query(User).filter(User.id == token_data.get("sub")).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return user


def get_current_user_record(user: User = Depends(current_user)) -> User:
    """Alias kept so existing handlers that want the row keep working."""
    return user


def current_user_token(user: User = Depends(current_user)) -> Dict:
    """Identity-only gate for handlers written against the token dict."""
    return {"sub": str(user.id), "type": user.user_type}


def require_patient(user: User = Depends(current_user)) -> User:
    if user.user_type != "patient":
        raise HTTPException(status_code=403, detail="Access denied. Required role: patient")
    return user


def require_patient_token(user: User = Depends(require_patient)) -> Dict:
    return {"sub": str(user.id), "type": user.user_type}


def require_approved_researcher(user: User = Depends(current_user)) -> User:
    """Active, verified, explicitly approved researcher.

    All three conditions are separate. A verified address proves only control
    of a mailbox, so approval stays a human decision made out of band and
    recorded on the row.
    """
    if user.user_type != "researcher":
        raise HTTPException(status_code=403, detail="Access denied. Required role: researcher")
    if not user.is_verified:
        raise HTTPException(
            status_code=403,
            detail=(
                "Your identity and affiliation have not been confirmed yet. "
                "An operator confirms this directly; there is no email link, "
                "because controlling a mailbox does not establish who you are "
                "at an institution."
            ),
        )
    if user.researcher_approved_at is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "Your researcher account is pending approval. Research features "
                "unlock once an administrator approves it."
            ),
        )
    return user


def require_researcher_token(user: User = Depends(require_approved_researcher)) -> Dict:
    return {"sub": str(user.id), "type": user.user_type}


def require_institution_user(user: User = Depends(current_user)) -> User:
    """Institution or admin, and an institution account must be scoped to one.

    An institution account with no institution_id could otherwise read and
    write across every institution.
    """
    if user.user_type not in ("institution", "admin"):
        raise HTTPException(
            status_code=403, detail="Access denied. Required role: institution, admin"
        )
    if user.user_type == "institution" and not user.institution_id:
        raise HTTPException(
            status_code=403,
            detail="This institution account is not linked to an institution.",
        )
    return user


def require_study_access(db: Session, study_id: str, user_id: str) -> "Study":
    """Return the study if the user is its PI or an accepted collaborator, else 403"""
    study = db.query(Study).filter(Study.id == study_id).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")

    if study.user_id == user_id:
        return study

    collaborator = db.query(StudyCollaborator).filter(
        StudyCollaborator.study_id == study_id,
        StudyCollaborator.user_id == user_id,
        StudyCollaborator.status == "accepted",
    ).first()
    if not collaborator:
        raise HTTPException(status_code=403, detail="You do not have access to this study")
    return study


def require_export_access(db: Session, study_id: str, user_id: str) -> "Study":
    """Return the study if the user can export its data, else 403"""
    study = db.query(Study).filter(Study.id == study_id).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")

    if study.user_id == user_id:
        return study

    collaborator = db.query(StudyCollaborator).filter(
        StudyCollaborator.study_id == study_id,
        StudyCollaborator.user_id == user_id,
        StudyCollaborator.status == "accepted",
    ).first()
    permissions = collaborator.permissions if collaborator else {}
    if collaborator and permissions and permissions.get("export") is True:
        return study

    raise HTTPException(status_code=403, detail="You do not have export access to this study")


def scrub_deidentified_data(value: Any) -> Any:
    """Remove direct identifiers from extracted record JSON."""
    return deidentify_record(value)


def record_consented_scope(db: Session, enrollment, study) -> None:
    """Pin this enrolment to the study as it stands right now.

    Called wherever a person says yes — joining, and re-affirming after a
    change — so there is one definition of what they agreed to rather than
    two that can drift.
    """
    cohort = db.query(ResearchCohort).filter(
        ResearchCohort.id == study.cohort_id
    ).first() if study.cohort_id else None
    enrollment.consented_scope = scope_of(study, cohort)
    enrollment.consented_scope_digest = scope_digest(study, cohort)


def enrollment_needs_reconsent(db: Session, enrollment, study) -> bool:
    """True when the study has moved away from what this person agreed to.

    An enrolment with no recorded baseline predates scope tracking. It is not
    treated as needing re-consent, because nothing here knows what that person
    was originally shown, and mass-withdrawing people on a guess would be its
    own harm. The self-audit reports how many are in that state.
    """
    if not enrollment.consented_scope_digest:
        return False
    cohort = db.query(ResearchCohort).filter(
        ResearchCohort.id == study.cohort_id
    ).first() if study.cohort_id else None
    return enrollment.consented_scope_digest != scope_digest(study, cohort)


def study_cohort_digest(db: Session, study_id: str) -> Optional[str]:
    """Fingerprint of the population a study currently draws on.

    None when the study has no cohort attached, which is a real state: a
    study can exist before its population is defined, and there is nothing to
    pin until it is.
    """
    study = db.query(Study).filter(Study.id == study_id).first()
    if not study or not study.cohort_id:
        return None
    cohort = db.query(ResearchCohort).filter(
        ResearchCohort.id == study.cohort_id
    ).first()
    return criteria_digest(cohort.criteria) if cohort else None


def current_export_approvals(db: Session, study_id: str) -> List[RegulatorySubmission]:
    """Study-level regulatory submissions that have not expired."""
    now = datetime.utcnow()
    return db.query(RegulatorySubmission).filter(
        RegulatorySubmission.study_id == study_id,
        RegulatorySubmission.institution_id == None,
        or_(RegulatorySubmission.expires_at == None, RegulatorySubmission.expires_at > now),
    ).all()


def require_current_export_approvals(db: Session, study_id: str) -> None:
    now = datetime.utcnow()
    submissions = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.study_id == study_id,
        RegulatorySubmission.institution_id == None,
        or_(RegulatorySubmission.expires_at == None, RegulatorySubmission.expires_at > now),
    ).all()
    irb = any(s.document_type == "irb_protocol" and s.status == "approved" for s in submissions)
    dua = any(s.document_type == "dua" and s.status in {"approved", "signed"} for s in submissions)
    if not irb or not dua:
        raise HTTPException(status_code=400, detail="An unexpired study-level IRB approval and signed DUA are required")

    # An approval covers a population, not a study name. If the cohort has
    # been redefined since it was granted, the extract would draw people no
    # reviewer ever saw — and the approval would travel silently with it.
    #
    # Approvals recorded before the population was pinned carry no digest.
    # Those are not blocked: this cannot retroactively know what a reviewer
    # was shown, and refusing every historical approval would be a guess
    # dressed as a control. The self-audit reports them instead.
    current = study_cohort_digest(db, study_id)
    stale = [
        s for s in submissions
        if s.approved_cohort_digest and s.approved_cohort_digest != current
    ]
    if stale:
        audit_logger.warning(
            f"AUDIT: export_blocked_population_changed study={study_id} "
            f"approvals={[str(s.id) for s in stale]}"
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "The cohort has been redefined since this study was approved, "
                "so the approval no longer describes the people who would be "
                "released. Restore the approved definition, or seek approval "
                "for the new one."
            ),
        )


def eligible_export_records(db: Session, study: Study):
    patient_ids = _consented_patient_ids(db)
    enrollments = db.query(StudyEnrollment).filter(
        StudyEnrollment.study_id == study.id, StudyEnrollment.status == "enrolled",
        StudyEnrollment.patient_id.in_(patient_ids),
    ).all()
    # Anyone whose study has moved away from what they agreed to leaves the
    # pool until they say otherwise. Silence is not consent, and defaulting
    # the other way would make the re-consent screen an announcement rather
    # than a question.
    enrolled = {
        str(e.patient_id) for e in enrollments
        if not enrollment_needs_reconsent(db, e, study)
    }
    records = db.query(ExtractedMedicalData).filter(
        ExtractedMedicalData.patient_id.in_(enrolled)
    ).order_by(ExtractedMedicalData.patient_id, ExtractedMedicalData.original_year, ExtractedMedicalData.created_at).all() if enrolled else []
    if study.cohort_id:
        cohort = db.query(ResearchCohort).filter(ResearchCohort.id == study.cohort_id).first()
        if not cohort:
            raise HTTPException(status_code=409, detail="The study cohort is no longer available")
        matched = matching_patient_ids(records, CohortCriteria.model_validate(cohort.criteria))
        records = [record for record in records if str(record.patient_id) in matched]
    return records


def releases_containing_subject(db: Session, patient_id: str) -> List["DataRelease"]:
    """Releases whose manifest recorded this patient as a subject.

    `subject_ids` is JSON, and JSON containment is not portable between
    SQLite and PostgreSQL, so the filter runs in Python. Releases are rare
    events measured in tens, not millions of rows; correctness across both
    engines is worth more here than an index.
    """
    patient_id = str(patient_id)
    return [
        release for release in db.query(DataRelease).all()
        if patient_id in {str(s) for s in (release.subject_ids or [])}
    ]


def record_revocation_obligations(db: Session, patient_id: str, reason: str) -> List["DataRelease"]:
    """Flag every release that already carried this patient.

    Revocation stops future extracts immediately, but data already handed to
    a researcher is outside the system. Marking the release is what turns a
    revocation into a tracked obligation rather than a silent status change.
    Nothing here can retrieve the file; only a person can.
    """
    now = datetime.utcnow()
    affected = releases_containing_subject(db, patient_id)
    for release in affected:
        if release.withdrawal_required_at is None:
            release.withdrawal_required_at = now
            release.withdrawal_reason = reason
    return affected


def revoke_consents(db: Session, patient_id: str, consents, reason: str) -> List["DataRelease"]:
    """The one way a consent becomes revoked. Callers commit.

    Revocation has three effects and every path must have all of them: the
    status and its timestamp, an entry in the patient's access log, and the
    obligation flag on every release that already carried this patient. Two
    paths used to exist and each dropped a different one. A third, written
    by hand for a new feature, is the predictable next bug, so
    tests/test_agent_text_contracts.py fails any assignment of "revoked" to a
    consent outside this function.
    """
    now = datetime.utcnow()
    for consent in consents:
        consent.status = "revoked"
        consent.revoked_at = now
        db.add(DataAccessLog(
            patient_id=consent.patient_id,
            access_type="consent_revocation",
            data_type=consent.consent_type,
            purpose=f"Consent revoked: {consent.consent_type}",
            record_count=0,
        ))
    if not consents:
        return []
    return record_revocation_obligations(db, str(patient_id), reason)


def csv_cell(value):
    text_value = str(value)
    return "'" + text_value if text_value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else text_value


def _requested_quasi_identifiers(selected, include_year: bool) -> list:
    """The fields in the export a researcher is able to remove.

    Advice to drop something they cannot deselect is advice they cannot
    take, so the guidance is restricted to the variables they chose, plus
    the year when they asked for it.
    """
    fields = [name.split(".", 1)[1] for name in selected if "." in name]
    if include_year:
        fields.append("original_year")
    return fields


def _released_year(record, include_year: bool):
    """The year this row discloses, or None when the study declined it.

    The column stays in the schema either way and is simply blank, so a
    consumer parsing the header is unaffected.
    """
    if not include_year:
        return None
    return record.original_year


def _variables_present(scrubbed, requested_fields):
    """What share of the variables this researcher asked for the row carries.

    Scored against the request, not against everything a record of this kind
    could hold. Two earlier versions of this column were both constants: the
    stored 100.0 was fabricated at import, and measuring the projection
    against the full expected set produced the same number on every row,
    because what the projection contains is decided by the query rather than
    by the patient.

    Scoring the *stored* record instead would vary per row, but it would
    describe fields that were not released — a number about withheld data is
    a channel about withheld data, and this file is the disclosure boundary.

    So: of the variables you requested, how many did this row actually fill.
    That varies by record, describes only what is in the file, and is
    something a researcher can act on.
    """
    if not requested_fields:
        return ""
    present = sum(1 for name in requested_fields
                  if (scrubbed or {}).get(name) not in (None, "", [], {}))
    return round(100.0 * present / len(requested_fields), 1)


def process_extraction_job(db: Session, job: ExtractionJob, study: Study, requester_user_id: str) -> None:
    """Build a consent-gated limited dataset CSV for an extraction job"""
    now = datetime.utcnow()
    records = eligible_export_records(db, study)
    selected = set(job.selected_variables or [])
    # Default true for rows written before the column existed.
    include_year = job.include_year if job.include_year is not None else True
    exported_record_ids = []

    rows_by_patient: Dict[str, int] = {}
    export_rows = []
    scrubbed_records = []
    risk_rows = []
    exported_provenance = []
    for record in records:
        patient_id = str(record.patient_id)
        projected = {key: value for key, value in payload(record).items()
                     if f"{record.data_category}.{key}" in selected}
        if not projected:
            continue
        rows_by_patient[patient_id] = rows_by_patient.get(patient_id, 0) + 1
        exported_record_ids.append(str(record.id))
        patient_pseudonym = "P-" + hashlib.sha256(f"{study.id}:{patient_id}".encode()).hexdigest()[:12]
        scrubbed = deidentify_record(projected)
        scrubbed_records.append(scrubbed)
        scrubbed_type = deidentify_record(record.data_type or "")
        released_year = _released_year(record, include_year)
        export_rows.append([
            patient_pseudonym,
            record.data_category,
            csv_cell(scrubbed_type),
            released_year if released_year is not None else "",
            # Of the variables requested for this category, how many this row
            # filled. A quality signal is something a researcher filters or
            # weights by, so it has to vary with the record and describe only
            # what is in the file. See _variables_present().
            _variables_present(scrubbed, [
                name.split(".", 1)[1] for name in selected
                if name.startswith(f"{record.data_category}.")
            ]),
            json.dumps(scrubbed),
        ])
        exported_provenance.append(record.provenance)
        # Measure what the file actually discloses, not what the database
        # holds: the pseudonym, the year and the scrubbed payload are the only
        # things a recipient sees, and they are what an adversary would link on.
        risk_rows.append({
            "subject_id": patient_pseudonym,
            "data_category": record.data_category,
            "data_type": scrubbed_type,
            # The year as released, not as stored. The measurement has to
            # describe the file: blocking an extract over a year the file
            # does not contain would be measuring the database instead.
            "original_year": released_year,
            "payload": scrubbed,
        })

    residual_count = sum(
        len(find_residual_identifiers(scrubbed))
        for scrubbed in scrubbed_records
    )
    if residual_count:
        job.status = "failed"
        job.error_message = (
            "De-identification verification failed: "
            f"{residual_count} potential identifier(s) detected; export blocked"
        )
        job.result_csv = None
        job.completed_at = now
        db.commit()
        return

    # Direct identifiers are gone; residual re-identification risk is not.
    # Subjects contribute several rows each, so the linkable unit is the
    # subject, not the row.
    # l-diversity is enforced only on attributes the cohort did not select
    # on. A study of AML patients is uniform in diagnosis by construction, and
    # blocking it for that would block every targeted study while protecting
    # nobody — the study's own definition already says what it is about.
    cohort_criteria = None
    if study.cohort_id:
        cohort_row = db.query(ResearchCohort).filter(
            ResearchCohort.id == study.cohort_id).first()
        cohort_criteria = cohort_row.criteria if cohort_row else None

    risk = assess_records(
        risk_rows, threshold_k=MIN_EXPORT_K, threshold_l=MIN_EXPORT_L,
        sensitive_attributes=enforceable_sensitive_attributes(cohort_criteria),
        collapse_by_subject=True,
    )
    job.disclosure_risk = risk.as_dict()
    if not risk.meets_threshold:
        job.status = "failed"
        if risk.min_k < MIN_EXPORT_K:
            # "Drop identifying variables" is advice with no object. The
            # classes are already measured, so which variable to change is
            # knowable here rather than by the researcher guessing across
            # round trips. See api/disclosure_guidance.py.
            guidance = advise(
                risk_rows, threshold_k=MIN_EXPORT_K,
                requested_fields=_requested_quasi_identifiers(
                    selected, include_year),
                collapse_by_subject=True,
            )
            job.error_message = (
                "Disclosure risk above threshold: "
                f"smallest group contains {risk.min_k} subject(s), "
                f"minimum {MIN_EXPORT_K} required; "
                f"{risk.at_risk_records} subject(s) affected. Export blocked. "
                + guidance
            )
        else:
            # k alone would have passed this. Say which attribute sank it,
            # because "blocked" without a reason leaves a researcher changing
            # things at random.
            job.error_message = (
                "Attribute disclosure above threshold: every subject in the "
                f"smallest group shares the same {risk.least_diverse_attribute}"
                f" ({risk.min_l} distinct value(s), minimum {MIN_EXPORT_L} "
                "required). Group size alone does not hide a value everyone in "
                "the group shares. Broaden the cohort, or drop "
                f"{risk.least_diverse_attribute} from the requested variables."
            )
        job.result_csv = None
        job.completed_at = now
        db.commit()
        return

    # Two files that differ by a handful of subjects identify those subjects
    # to whoever holds both, and each file on its own clears every check
    # above. Compared here, before the CSV exists, because a built file is a
    # file that can leak. See api/release_differencing.py for why releases get
    # a control that cohort counts deliberately do not.
    subject_ids = sorted(rows_by_patient)
    review = db.query(ReleaseReview).filter(
        ReleaseReview.job_id == str(job.id),
        ReleaseReview.status == "approved",
    ).first()
    approved_digest = review.reviewed_subject_digest if review else None
    current_digest = subject_digest(subject_ids)

    if approved_digest is None or approved_digest != current_digest:
        prior_releases = db.query(DataRelease).filter(
            DataRelease.job_id != str(job.id)
        ).order_by(DataRelease.released_at.desc()).limit(200).all()
        collision = find_collision(
            subject_ids, prior_releases, threshold=MIN_EXPORT_K,
            requester_user_id=requester_user_id, study_id=str(study.id),
        )
        if collision is not None:
            # An approval covers the people it was granted for. If the set
            # moved since the decision, the reviewer never saw these subjects.
            stale = approved_digest is not None
            job.status = "held_for_review"
            job.result_csv = None
            job.error_message = collision.for_requester() + (
                " The people in this extract changed since it was last "
                "reviewed, so it needs looking at again." if stale else ""
            )
            job.completed_at = None
            db.add(ReleaseReview(
                job_id=str(job.id), study_id=str(study.id),
                requested_by_user_id=str(requester_user_id),
                prior_release_id=collision.prior_release_id,
                subjects_differing=collision.difference,
                threshold=collision.threshold,
                collision_shape=collision.shape(),
                detail=collision.for_reviewer(),
                reviewed_subject_digest=current_digest,
                status="pending",
            ))
            audit_logger.warning(
                f"AUDIT: release_held job={job.id} study={study.id} "
                f"by={requester_user_id} shape={collision.shape()} "
                f"differing={collision.difference}"
            )
            db.commit()
            return

    output = io.StringIO()
    writer = csv.writer(output)
    # Named for what it measures. "quality_score" invited a reading the
    # number could not support, and "completeness_pct" suggested the record
    # was being measured when what is measured is this request against it.
    writer.writerow(["patient_pseudonym", "data_category", "data_type", "year",
                     "variables_present_pct", "data_json"])
    writer.writerows(export_rows)

    csv_content = output.getvalue()
    job.result_csv = csv_content
    job.status = "completed"
    job.completed_at = now
    job.patient_count = len(rows_by_patient)
    job.source_patient_ids = sorted(rows_by_patient)
    job.source_record_ids = exported_record_ids
    job.download_url = f"/api/extraction/jobs/{job.id}/download"
    job.download_expires_at = now + timedelta(days=7)

    # Record what left, immutably. Without this, a revocation has no way to
    # find who already holds the patient's data, and no result built on this
    # extract can be reproduced or checked.
    # Already loaded above for the l-diversity scope.
    manifest = build_manifest(
        job_id=str(job.id),
        study_id=str(study.id),
        study_name=study.name or "",
        released_to=requester_user_id,
        released_at=now.isoformat(),
        variables=sorted(selected),
        subject_count=len(rows_by_patient),
        record_count=len(export_rows),
        content_digest=digest(csv_content),
        cohort_criteria=cohort_criteria,
        disclosure_risk=job.disclosure_risk,
        provenance=provenance_module.summarize(exported_provenance),
        approvals=[
            {"id": str(a.id), "document_type": a.document_type,
             "status": a.status,
             "expires_at": a.expires_at.isoformat() if a.expires_at else None}
            for a in current_export_approvals(db, str(study.id))
        ],
        deidentification_level=job.deidentification_level or "limited_dataset",
    )
    db.add(DataRelease(
        job_id=str(job.id), study_id=str(study.id),
        released_to_user_id=requester_user_id,
        manifest=manifest, manifest_digest=manifest_digest(manifest),
        content_digest=manifest["content_digest"],
        subject_count=len(rows_by_patient), record_count=len(export_rows),
        subject_ids=sorted(rows_by_patient), released_at=now,
    ))

    for patient_id, record_count in rows_by_patient.items():
        db.add(DataAccessLog(
            user_id=requester_user_id, patient_id=patient_id,
            access_type="research_extraction", data_type="extracted_medical_data",
            purpose=f"Synthetic extract for study: {study.name}", record_count=record_count,
        ))

    db.commit()


def hash_password(password: str) -> str:
    """Hash password using PBKDF2-HMAC-SHA256 (stdlib, no native deps)"""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS
    ).hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify current hashes and legacy formats for upgrade on successful login."""
    if not hashed_password:
        return False

    if hashed_password.startswith("pbkdf2_sha256$"):
        try:
            _, iterations, salt, digest = hashed_password.split("$", 3)
            candidate = hashlib.pbkdf2_hmac(
                "sha256", plain_password.encode(), salt.encode(), int(iterations)
            ).hex()
            return hmac.compare_digest(candidate, digest)
        except (ValueError, TypeError):
            return False

    # The original API stored lowercase SHA-256 hex (ef2b4a08). Only accept
    # that exact format; login immediately replaces it with salted PBKDF2.
    if len(hashed_password) == 64 and all(c in '0123456789abcdef' for c in hashed_password):
        return hmac.compare_digest(hashlib.sha256(plain_password.encode()).hexdigest(), hashed_password)

    # Legacy bcrypt hash from earlier deployments; bcrypt truncates at 72 bytes
    try:
        import bcrypt
        return bcrypt.checkpw(plain_password.encode()[:72], hashed_password.encode())
    except Exception:
        audit_logger.warning("Legacy bcrypt verification unavailable or failed")
        return False


def is_legacy_password_hash(hashed_password: str) -> bool:
    """True for hashes that predate the PBKDF2 scheme"""
    return bool(hashed_password) and not hashed_password.startswith("pbkdf2_sha256$")


def validate_password_strength(password: str) -> str | None:
    """Validate password meets minimum complexity requirements.
    Returns error message or None if valid."""
    if len(password) < 12:
        return "Password must be at least 12 characters long"
    if not re.search(r'[A-Z]', password):
        return "Password must contain at least one uppercase letter"
    if not re.search(r'[a-z]', password):
        return "Password must contain at least one lowercase letter"
    if not re.search(r'[0-9]', password):
        return "Password must contain at least one digit"
    if not re.search(r'[!@#$%^&*(),.?":{}|<>]', password):
        return "Password must contain at least one special character"
    return None


def get_client_ip(request: Request) -> str:
    """Get client IP address"""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def has_active_consent(db: Session, patient_id: str, consent_type: str) -> bool:
    """Check whether a patient has a currently active consent of the given type"""
    return db.query(Consent).filter(
        Consent.patient_id == str(patient_id),
        Consent.consent_type == consent_type,
        Consent.status == "active",
    ).first() is not None


def _consented_patient_ids(db: Session) -> List[str]:
    """Return patients with active, unexpired research data sharing consent."""
    now = datetime.utcnow()
    patient_ids = db.query(PatientProfile.id).join(
        Consent,
        Consent.patient_id == PatientProfile.id,
    ).filter(
        Consent.consent_type == "research_data_sharing",
        Consent.status == "active",
        or_(Consent.expires_at == None, Consent.expires_at > now),
    ).distinct().all()
    return [str(patient_id) for (patient_id,) in patient_ids]


def get_enrolled_count(db: Session, study_id: str) -> int:
    """Count patients actively enrolled in a study"""
    return db.query(func.count(StudyEnrollment.id)).filter(
        StudyEnrollment.study_id == study_id,
        StudyEnrollment.status == "enrolled",
    ).scalar() or 0


# ============== Auth Endpoints ==============

PASSWORD_RULES = [
    "At least 12 characters",
    "An uppercase and a lowercase letter",
    "A digit",
    'A symbol such as ! @ # $ % ^ & * ( ) , . ? " : { } | < >',
]


@app.get("/api/auth/registration")
async def registration_status():
    """Whether account creation is open, so the sign-up page can be honest.

    Without this, the page has two bad options: show a form that fails with a
    403 after someone has typed their details, or show no form at all, so
    nobody can register even after an operator opens enrollment. It answers
    one yes/no that every visitor would learn by submitting anyway, plus the
    password rules, so nobody has to fail the check to find out what it is.
    """
    return {
        "open": SELF_SERVICE_REGISTRATION_ENABLED,
        "roles": ["patient", "researcher"],
        "password_rules": PASSWORD_RULES,
    }


@app.post("/api/auth/register", response_model=TokenResponse)
async def register(user: UserCreate, db: Session = Depends(get_db)):
    """Register a new user when an operator has opened pilot enrollment."""
    if not SELF_SERVICE_REGISTRATION_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Self-service registration is closed. Request pilot access through the contact page.",
        )

    user_repo = UserRepository(db)

    # Validate password strength
    password_error = validate_password_strength(user.password)
    if password_error:
        raise HTTPException(status_code=400, detail=password_error)

    # Check if email exists
    existing = user_repo.get_by_email(user.email)
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")

    # Create user
    user_type = "patient" if user.user_type == "patient" else "researcher"
    new_user = user_repo.create(
        email=user.email,
        password_hash=hash_password(user.password),
        name=user.name,
        user_type=user_type,
        organization=user.organization,
    )

    # Create patient profile if patient
    if user_type == "patient":
        patient_repo = PatientRepository(db)
        patient_repo.create_profile(new_user.id)

    # Use the persisted role, never the request body, so the JWT can never
    # carry a role the database does not agree with.
    token = create_token(str(new_user.id), new_user.user_type)

    return TokenResponse(
        access_token=token,
        user=UserResponse(
            id=str(new_user.id),
            email=new_user.email,
            name=new_user.name,
            organization=new_user.organization,
            user_type=new_user.user_type,
            created_at=new_user.created_at,
            is_verified=new_user.is_verified,
        )
    )


@app.post("/api/auth/login", response_model=TokenResponse)
async def login(credentials: UserLogin, db: Session = Depends(get_db)):
    """Login user"""
    user_repo = UserRepository(db)
    user = user_repo.get_by_email(credentials.email)

    if not user or not user.is_active or not verify_password(credentials.password, user.password_hash):
        audit_logger.warning(f"Failed login attempt for email: {credentials.email}")
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Transparently upgrade legacy SHA-256 and bcrypt hashes to PBKDF2
    if is_legacy_password_hash(user.password_hash):
        user.password_hash = hash_password(credentials.password)
        db.commit()

    # Update last login
    user_repo.update_last_login(user.id)

    token = create_token(str(user.id), user.user_type)

    return TokenResponse(
        access_token=token,
        user=UserResponse(
            id=str(user.id),
            email=user.email,
            name=user.name,
            organization=user.organization,
            user_type=user.user_type,
            created_at=user.created_at,
            is_verified=user.is_verified,
        )
    )


@app.get("/api/auth/me", response_model=UserResponse)
async def get_current_user(
    token_data: Dict = Depends(current_user_token),
    db: Session = Depends(get_db)
):
    """Get current user profile"""
    user_repo = UserRepository(db)
    user = user_repo.get_by_id(UUID(token_data["sub"]))

    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")

    return UserResponse(
        id=str(user.id),
        email=user.email,
        name=user.name,
        organization=user.organization,
        user_type=user.user_type,
        created_at=user.created_at,
        is_verified=user.is_verified,
    )


# ============== Patient Portal Endpoints ==============

@app.get("/api/patient/profile", response_model=PatientProfileResponse)
async def get_patient_profile(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get patient portal profile"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))

    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    # Get counts
    consents = patient_repo.get_consents(profile.id)
    active_consents = len([c for c in consents if c.status == "active"])
    studies_count = patient_repo.get_studies_count(profile.id)
    access_logs = patient_repo.get_data_access_log(profile.id)

    return PatientProfileResponse(
        id=str(profile.id),
        points_balance=profile.points_balance,
        total_points_earned=profile.total_points_earned,
        engagement_level=profile.engagement_level,
        consents_active=active_consents,
        studies_contributing=studies_count,
        data_accesses=len(access_logs),
    )


@app.get("/api/patient/consents", response_model=List[ConsentResponse])
async def get_patient_consents(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get patient's consents"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))

    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    consents = patient_repo.get_consents(profile.id)

    return [
        ConsentResponse(
            id=str(c.id),
            consent_type=c.consent_type,
            status=c.status,
            signed_date=c.signed_date,
            expires_at=c.expires_at,
        )
        for c in consents
    ]


@app.post("/api/patient/consents", response_model=ConsentResponse)
async def sign_consent(
    consent: ConsentRequest,
    request: Request,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Exercise the consent prototype in an approved synthetic-data pilot."""
    if not SYNTHETIC_FHIR_UPLOADS_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Consent simulation is disabled outside approved synthetic-data pilots.",
        )

    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))

    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    new_consent = patient_repo.create_consent(
        patient_id=profile.id,
        consent_type=consent.consent_type,
        consent_options=consent.consent_options,
        signature=consent.signature,
        ip_address=get_client_ip(request),
    )

    return ConsentResponse(
        id=str(new_consent.id),
        consent_type=new_consent.consent_type,
        status=new_consent.status,
        signed_date=new_consent.signed_date,
        expires_at=new_consent.expires_at,
    )


@app.get("/api/patient/rewards")
async def get_patient_rewards(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get patient rewards history"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))

    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    rewards = patient_repo.get_rewards_history(profile.id)

    return {
        "total_earned": profile.total_points_earned,
        "available_balance": profile.points_balance,
        "has_monetary_value": False,
        "history": [
            {
                "date": r.created_at.strftime("%Y-%m-%d"),
                "activity": r.description,
                "points": r.points,
            }
            for r in rewards
        ]
    }


@app.post("/api/researcher/studies/{study_id}/results")
async def publish_study_result(
    study_id: str,
    request: StudyResultRequest,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Publish a plain-language finding to the study's participants.

    Written by the study team and shown only to enrolled patients. It is a
    research finding, not advice about the reader's own care, and the patient
    view says so on every result.
    """
    study = require_study_access(db, study_id, token_data["sub"])

    release = None
    if request.release_id:
        release = db.query(DataRelease).filter(
            DataRelease.id == request.release_id,
            DataRelease.study_id == str(study.id),
        ).first()
        if not release:
            raise HTTPException(
                status_code=404,
                detail="That release does not belong to this study.",
            )

    result = StudyResult(
        study_id=str(study.id),
        title=request.title,
        plain_language_summary=request.plain_language_summary,
        citation=request.citation,
        release_id=str(release.id) if release else None,
        published_by=token_data["sub"],
    )
    db.add(result)
    db.commit()
    db.refresh(result)

    participants = db.query(StudyEnrollment).filter(
        StudyEnrollment.study_id == str(study.id),
        StudyEnrollment.status == "enrolled",
    ).count()
    return {
        "id": str(result.id),
        "study_id": str(study.id),
        "published_at": result.published_at.isoformat(),
        "visible_to_participants": participants,
        # The dataset this finding cites, so it can be reproduced against the
        # exact bytes that produced it.
        "release_id": str(release.id) if release else None,
        "dataset_digest": release.content_digest if release else None,
    }


@app.get("/api/researcher/studies/{study_id}/results")
async def list_study_results(
    study_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Findings already published to this study's participants."""
    study = require_study_access(db, study_id, token_data["sub"])
    results = db.query(StudyResult).filter(
        StudyResult.study_id == str(study.id)
    ).order_by(StudyResult.published_at.desc()).all()
    return [
        {
            "id": str(r.id), "title": r.title,
            "plain_language_summary": r.plain_language_summary,
            "citation": r.citation,
            "published_at": r.published_at.isoformat(),
        }
        for r in results
    ]


@app.get("/api/patient/study-results")
async def get_patient_study_results(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """What came of the studies this patient joined.

    Scoped to studies they are actually enrolled in. Every result carries the
    same framing: this is a finding about a group, not guidance about the
    reader, and it does not replace a conversation with their own clinician.
    """
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    study_ids = [
        str(sid) for (sid,) in db.query(StudyEnrollment.study_id).filter(
            StudyEnrollment.patient_id == str(profile.id),
            StudyEnrollment.status == "enrolled",
        ).all()
    ]
    if not study_ids:
        return []

    results = db.query(StudyResult).filter(
        StudyResult.study_id.in_(study_ids)
    ).order_by(StudyResult.published_at.desc()).all()
    study_names = {
        str(study.id): study.name
        for study in db.query(Study).filter(Study.id.in_(study_ids)).all()
    }

    return [
        {
            "id": str(r.id),
            "study_name": study_names.get(str(r.study_id), "Unknown study"),
            "title": r.title,
            "plain_language_summary": r.plain_language_summary,
            "citation": r.citation,
            "published_at": r.published_at.isoformat(),
            "disclaimer": (
                "This describes what researchers found across a group of "
                "participants. It is not advice about your own care and does "
                "not replace talking to your clinician."
            ),
        }
        for r in results
    ]


@app.get("/api/patient/contribution")
async def get_patient_contribution(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """What this person's contribution actually did, and where it stopped.

    This replaces the points balance as the answer to "what did my data do".
    A number that goes up is not an answer; a chain that says where it ends
    is. Reads only, and scoped entirely to the caller.
    """
    from .contribution import build_contribution

    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    return build_contribution(db, str(profile.id))


class ReconsentDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    # Two real answers. There is no third that means "decide for me".
    decision: Literal["continue", "withdraw"]


@app.get("/api/patient/reconsent")
async def get_pending_reconsent(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Studies that have changed since this person agreed to them.

    Their records are already out of the eligible pool for these — this is
    the question, not a warning about something that has already happened.
    """
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    enrollments = db.query(StudyEnrollment).filter(
        StudyEnrollment.patient_id == str(profile.id),
        StudyEnrollment.status == "enrolled",
    ).all()
    studies = {
        str(s.id): s for s in db.query(Study).filter(
            Study.id.in_([e.study_id for e in enrollments])
        ).all()
    } if enrollments else {}

    pending = []
    for enrollment in enrollments:
        study = studies.get(str(enrollment.study_id))
        if not study or not enrollment_needs_reconsent(db, enrollment, study):
            continue
        cohort = db.query(ResearchCohort).filter(
            ResearchCohort.id == study.cohort_id
        ).first() if study.cohort_id else None
        pending.append({
            "study_id": str(study.id),
            "study_name": study.name,
            "changes": describe_change(enrollment.consented_scope,
                                       scope_of(study, cohort)),
            "current_purpose": study.description,
            "current_eligibility": study.eligibility_summary,
            "note": (
                "Your records are not being used for this study while the "
                "question is open. Nothing happens until you answer, and "
                "choosing not to answer keeps them out."
            ),
        })
    return pending


@app.post("/api/patient/reconsent/{study_id}")
async def answer_reconsent(
    study_id: str,
    body: ReconsentDecision,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Continue in a changed study, or leave it."""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    enrollment = db.query(StudyEnrollment).filter(
        StudyEnrollment.study_id == study_id,
        StudyEnrollment.patient_id == str(profile.id),
        StudyEnrollment.status == "enrolled",
    ).first()
    if not enrollment:
        raise HTTPException(status_code=404, detail="You are not enrolled in this study")

    study = db.query(Study).filter(Study.id == study_id).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")
    if not enrollment_needs_reconsent(db, enrollment, study):
        raise HTTPException(
            status_code=409,
            detail="This study has not changed since you agreed to it.",
        )

    if body.decision == "withdraw":
        enrollment.status = "withdrawn"
        enrollment.withdrawn_at = datetime.utcnow()
        db.commit()
        return {"decision": "withdraw",
                "message": "You have left this study. No further extract will include you."}

    record_consented_scope(db, enrollment, study)
    enrollment.reconsented_at = datetime.utcnow()
    db.add(DataAccessLog(
        user_id=token_data["sub"], patient_id=str(profile.id),
        access_type="study_reconsent", data_type="study_enrollment",
        purpose=f"Re-affirmed participation after a change: {study.name}",
    ))
    db.commit()
    return {"decision": "continue",
            "message": "Recorded. Your records are eligible for this study again."}


@app.get("/api/patient/data-releases")
async def get_patient_data_releases(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Releases that carried this patient's records, and where they stand.

    An access log says a query happened. This says a file exists, who has it,
    and whether revoking consent left an obligation behind. That is the
    question a patient actually asks, and it had no answer before.
    """
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    releases = releases_containing_subject(db, str(profile.id))
    study_names = {
        str(study.id): study.name
        for study in db.query(Study).filter(
            Study.id.in_([r.study_id for r in releases])
        ).all()
    } if releases else {}

    return [
        {
            "id": str(release.id),
            "study_name": study_names.get(str(release.study_id), "Unknown study"),
            "released_at": release.released_at.isoformat() if release.released_at else None,
            "downloaded": (release.download_count or 0) > 0,
            "first_downloaded_at": release.first_downloaded_at.isoformat() if release.first_downloaded_at else None,
            "subject_count": release.subject_count,
            "withdrawal_required": release.withdrawal_required_at is not None,
            "content_digest": release.content_digest,
        }
        for release in sorted(releases, key=lambda r: r.released_at or datetime.min, reverse=True)
    ]


@app.get("/api/releases/{release_id}/verify")
async def verify_release(
    release_id: str,
    # Not require_researcher_token: that dependency admits approved
    # researchers only, so an admin could never reach the branch below that
    # was written for them. A role check that excludes the role it means to
    # allow is worse than none — it reads as a control and is not one.
    token_data: Dict = Depends(require_role("researcher", "admin")),
    db: Session = Depends(get_db),
):
    """Re-derive the digest of the extract behind a release and compare it.

    A finding cites a release digest so a reader can hold the result to the
    data. Until this existed the citation could only be taken on trust: the
    manifest proved it still hashed to itself, and nothing ever re-hashed the
    file it described.

    Open to the researcher who received the release and to admins. It returns
    a verdict about bytes and no data, so it discloses nothing about the
    subjects — but it is still gated, because who has released what is not
    public either.
    """
    release = db.query(DataRelease).filter(DataRelease.id == release_id).first()

    user = db.query(User).filter(User.id == token_data["sub"]).first()
    is_admin = bool(user and user.user_type == "admin")
    visible = release is not None and (
        is_admin or str(release.released_to_user_id) == str(token_data["sub"]))
    # One answer for "no such release" and "not yours". Distinguishing them
    # would let anyone holding a release id learn whether it names a real
    # release, and who has released what is not public.
    if not visible:
        raise HTTPException(status_code=404, detail="Release not found")

    job = db.query(ExtractionJob).filter(
        ExtractionJob.id == release.job_id).first()
    check = verify_content(release, job)
    return {
        **check.as_dict(),
        # Whether the manifest is internally consistent is a separate
        # question from whether the file still matches it, and answering both
        # here stops one being mistaken for the other.
        "manifest_intact": verify_manifest(release.manifest or {},
                                           release.manifest_digest or ""),
        "released_at": release.released_at.isoformat() if release.released_at else None,
    }


@app.get("/api/researcher/release-obligations")
async def get_release_obligations(
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Releases this researcher holds where a patient has since revoked.

    The system cannot delete a file it does not hold. What it can do is tell
    the person who does hold it, and record that it told them.
    """
    releases = db.query(DataRelease).filter(
        DataRelease.released_to_user_id == token_data["sub"],
        DataRelease.withdrawal_required_at != None,
    ).order_by(DataRelease.withdrawal_required_at.desc()).all()

    study_names = {
        str(study.id): study.name
        for study in db.query(Study).filter(
            Study.id.in_([r.study_id for r in releases])
        ).all()
    } if releases else {}

    return [
        {
            "id": str(release.id),
            "study_name": study_names.get(str(release.study_id), "Unknown study"),
            "released_at": release.released_at.isoformat() if release.released_at else None,
            "downloaded": (release.download_count or 0) > 0,
            "withdrawal_required_at": release.withdrawal_required_at.isoformat(),
            "reason": release.withdrawal_reason,
            "content_digest": release.content_digest,
            "action_required": (
                "Destroy your local copy of this extract and confirm in writing."
                if (release.download_count or 0) > 0
                else "No copy was downloaded. No action required."
            ),
        }
        for release in releases
    ]


@app.get("/api/patient/data-access-log")
async def get_data_access_log(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get log of who accessed patient's data"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))

    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    logs = patient_repo.get_data_access_log(profile.id)

    return [
        {
            "date": log.created_at.strftime("%Y-%m-%d"),
            "institution": "Research Institution",  # Would join with user/institution
            "data_type": log.data_type,
            "purpose": log.purpose,
        }
        for log in logs
    ]


# ============== Enhanced Consent Endpoints ==============

@app.get("/api/consent/templates", response_model=List[ConsentTemplateResponse])
async def get_consent_templates(
    db: Session = Depends(get_db)
):
    """The acknowledgement text a pilot patient is asked to read.

    Not gated on the synthetic-upload flag. Reading and acknowledging the
    consent language is the workflow the pilot exists to evaluate; ingesting
    records is a separate, riskier capability. Tying them together left the
    patient portal empty on any deployment that had not enabled uploads,
    which is how production shipped.

    Read-only. This used to create the template on demand, so an
    unauthenticated GET wrote to the database; it is seeded at initialisation
    instead.
    """
    templates = db.query(ConsentTemplate).filter(
        ConsentTemplate.is_active == True,
        ConsentTemplate.name == PILOT_CONSENT_TEMPLATE_NAME,
    ).all()

    return [
        ConsentTemplateResponse(
            id=str(t.id),
            name=t.name,
            description=t.description,
            consent_type=effective_consent_type(t.consent_type),
            version=t.version,
            content=t.content,
            data_categories=t.data_categories or [],
            duration_months=t.duration_months,
        )
        for t in templates
    ]


@app.post("/api/consent/sign")
async def sign_consent_template(
    request: Request,
    consent_req: SignConsentRequest,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Record that this person read and acknowledged the pilot consent text.

    Not gated on the synthetic-upload flag. Reading the language and deciding
    whether to acknowledge it is the workflow the pilot exists to evaluate,
    and gating it behind record ingestion left every patient account on a
    deployment without uploads with nothing to do at all.

    What is recorded depends on what the deployment can actually honour, and
    this is the important part. Where the synthetic pilot is open, this
    records the research-data-sharing consent the cohort queries read. Where
    it is not, it records a prototype acknowledgement — a distinct type that
    no query treats as authorisation.

    That distinction exists so an acknowledgement can never be silently
    upgraded. Someone who ticked a box on a prototype has not agreed to their
    records being drawn into a cohort, and if uploads were switched on later
    a single shared consent type would have quietly turned the one into the
    other without anybody deciding to.
    """
    records_authorised = SYNTHETIC_FHIR_UPLOADS_ENABLED

    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")
    
    # Get the template
    template = db.query(ConsentTemplate).filter(
        ConsentTemplate.id == consent_req.template_id,
        ConsentTemplate.is_active == True,
        ConsentTemplate.name == "Synthetic Research Workflow",
    ).first()
    if not template:
        raise HTTPException(status_code=404, detail="Consent template not found")
    
    consent_type = effective_consent_type(template.consent_type)

    # Check if already has active consent of this type
    existing = db.query(Consent).filter(
        Consent.patient_id == profile.id,
        Consent.consent_type == consent_type,
        Consent.status == "active"
    ).first()
    
    if existing:
        raise HTTPException(status_code=400, detail="You already have an active consent of this type")
    
    # Calculate expiration
    expires_at = None
    if template.duration_months:
        expires_at = datetime.utcnow() + timedelta(days=template.duration_months * 30)
    
    # Create the consent
    new_consent = Consent(
        patient_id=profile.id,
        consent_type=consent_type,
        consent_version=template.version,
        status="active",
        consent_options=consent_req.consent_options,
        signed_date=datetime.utcnow(),
        expires_at=expires_at,
        signature=consent_req.signature,
        ip_address=get_client_ip(request),
    )
    db.add(new_consent)
    
    # Record a non-monetary pilot activity score for exercising the workflow.
    points_earned = 50
    reward = RewardsTransaction(
        patient_id=profile.id,
        transaction_type="earn",
        points=points_earned,
        description=f"Reviewed {template.name}",
        reference_type="consent",
        reference_id=str(new_consent.id),
    )
    db.add(reward)
    
    # Update patient points
    profile.points_balance += points_earned
    profile.total_points_earned += points_earned
    
    db.commit()
    
    return {
        "success": True,
        "consent_id": str(new_consent.id),
        "consent_type": new_consent.consent_type,
        "status": new_consent.status,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "points_earned": points_earned,
        "message": f"Test acknowledgement recorded. {points_earned} pilot activity points added (no monetary value).",
    }


@app.post("/api/consent/{consent_id}/revoke")
async def revoke_consent(
    consent_id: str,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Revoke an active consent"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")
    
    consent = db.query(Consent).filter(
        Consent.id == consent_id,
        Consent.patient_id == profile.id
    ).first()
    
    if not consent:
        raise HTTPException(status_code=404, detail="Consent not found")
    
    if consent.status != "active":
        raise HTTPException(status_code=400, detail="Consent is not active")
    
    # Say what revocation can and cannot undo. Future extracts stop; files a
    # researcher already downloaded are outside the system, so those releases
    # are flagged as outstanding obligations rather than described as recalled.
    affected = revoke_consents(
        db, str(profile.id), [consent], f"Consent {consent.id} revoked by patient"
    )
    db.commit()

    downloaded = [r for r in affected if (r.download_count or 0) > 0]
    return {
        "success": True,
        "message": "Consent has been revoked. No new extract can include your data.",
        "prior_releases": len(affected),
        "prior_releases_downloaded": len(downloaded),
        "outstanding_obligation": bool(downloaded),
        "note": (
            "Extracts already downloaded are held outside this system and cannot "
            "be recalled automatically. Each has been flagged for follow-up with "
            "the receiving researcher."
        ) if downloaded else (
            "No extract containing your data has been downloaded."
        ),
    }


# ============== Medical Records Connection Endpoints ==============

@app.get("/api/patient/connections", response_model=List[MedicalConnectionResponse])
async def get_medical_connections(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get patient's medical record connections"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")
    
    connections = db.query(MedicalRecordConnection).filter(
        MedicalRecordConnection.patient_id == profile.id
    ).all()
    
    return [
        MedicalConnectionResponse(
            id=str(c.id),
            source_type=c.source_type,
            source_name=c.source_name,
            connection_status=c.connection_status,
            last_sync=c.last_sync,
            records_synced=c.records_synced,
            created_at=c.created_at,
        )
        for c in connections
    ]


def _parse_fhir_year(value: Any) -> Optional[int]:
    """Coerce an already-truncated year, or a FHIR date, to a year.

    HIPAA Safe Harbor requires removing every date element more precise than
    the year for dates tied to an individual. An earlier implementation padded
    partial dates and returned a full ``date``, which persisted the source
    month and day. Only the year survives this function, and the parse
    boundary in fhir_ingest already truncates, so both layers agree.

    The integer branch matters. ``parse_fhir_bundle`` hands back an ``int``
    here, and a string-only version of this function returned ``None`` for
    every one of them — so every imported record was stored with no year at
    all. Nothing failed loudly: the column is nullable, and a missing year
    reads exactly like a record whose source never carried a date. What it
    actually did was drop those patients out of every date-scoped cohort.
    They had contributed, and were silently unreachable.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    match = re.match(r"^(\d{4})(?:-\d{2}(?:-\d{2}(?:T.*)?)?)?$", value.strip())
    return int(match.group(1)) if match else None


@app.post("/api/patient/connections/fhir")
async def connect_fhir_records(
    req: FHIRUploadRequest,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db),
):
    """Import a synthetic FHIR R4 Bundle in an explicitly enabled pilot."""
    if not SYNTHETIC_FHIR_UPLOADS_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="FHIR uploads are disabled. Use synthetic data only in an approved test environment.",
        )

    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))

    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    # Check for active consent
    active_consent = db.query(Consent).filter(
        Consent.patient_id == profile.id,
        Consent.consent_type == "research_data_sharing",
        Consent.status == "active"
    ).first()

    if not active_consent:
        raise HTTPException(
            status_code=400,
            detail="You must sign the Research Data Sharing consent before connecting medical records"
        )

    if not isinstance(req.bundle, dict) or req.bundle.get("resourceType") != "Bundle":
        raise HTTPException(status_code=400, detail="Not a valid FHIR Bundle")

    connection = MedicalRecordConnection(
        patient_id=profile.id,
        source_type="fhir_bundle",
        source_name=req.source_name,
        connection_status="connected",
        last_sync=datetime.utcnow(),
    )
    db.add(connection)
    db.commit()
    db.refresh(connection)

    parsed = parse_fhir_bundle(req.bundle)
    # Refuse what cannot be true before anything is stored. A malformed value
    # kept "just in case" gets counted in a feasibility search and averaged
    # into a finding; the contributor's data then makes the science worse.
    records, quarantined = partition_records(parsed)

    prepared_records = []
    deidentification_failed = False
    for record in records:
        scrubbed_data = deidentify_record(record["data"])
        if find_residual_identifiers(scrubbed_data):
            deidentification_failed = True
        prepared_records.append((record, scrubbed_data))

    if deidentification_failed:
        connection.connection_status = "error"
        connection.error_message = "De-identification check failed; upload rejected"
        connection.records_synced = 0
        db.commit()
        raise HTTPException(
            status_code=422,
            detail="Uploaded records could not be fully de-identified and were rejected",
        )

    for record, scrubbed_data in prepared_records:
        db.add(ExtractedMedicalData(
            connection_id=connection.id,
            patient_id=profile.id,
            data_category=record["data_category"],
            data_type=record["data_type"],
            original_year=_parse_fhir_year(record.get("original_year")),
            deidentified_data=scrubbed_data,
            # Measured, not asserted. This used to be the constant 100.0 with
            # is_verified=True and a timestamp beside it, which told a patient
            # their record was perfect and handed a researcher a quality
            # column that was the same fabricated number on every row.
            data_quality_score=quality_score(
                scrubbed_data, record["data_category"], record["data_type"]),
            # Completeness is not accuracy. Nothing on this platform confirms
            # that a value is correct, so nothing here claims verification.
            is_verified=False,
            verification_date=None,
            provenance=record.get("provenance"),
        ))

    records_imported = len(prepared_records)
    connection.records_synced = records_imported
    if records_imported:
        patient_repo.add_points(
            profile.id,
            100,
            f"Imported synthetic FHIR bundle ({connection.source_name})",
            "connection",
            str(connection.id),
        )
    db.commit()

    if records_imported:
        message = f"Successfully imported {records_imported} synthetic test records."
    else:
        message = "No supported clinical resources were found in the FHIR Bundle."
    if quarantined:
        message += (
            f" {len(quarantined)} entr{'y was' if len(quarantined) == 1 else 'ies were'} "
            "not stored because the values could not be true; details below."
        )
    return {
        "success": True,
        "connection_id": str(connection.id),
        "records_imported": records_imported,
        "message": message,
        # What was refused, and why, in terms the person who uploaded it can
        # match against their own file. Silently dropping entries would leave
        # them believing they contributed more than they did.
        "records_rejected": len(quarantined),
        "rejections": describe_rejections(quarantined),
    }


@app.get("/api/patient/extracted-data", response_model=List[ExtractedDataResponse])
async def get_extracted_data(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get patient's extracted de-identified data"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")
    
    extracted = db.query(ExtractedMedicalData).filter(
        ExtractedMedicalData.patient_id == profile.id
    ).order_by(ExtractedMedicalData.extracted_date.desc()).all()
    
    rows = []
    for e in extracted:
        # Computed here rather than read from the column. Rows stored before
        # completeness was measured still hold the constant 100.0, and a
        # stale number in a database cannot lie to anyone if no read path
        # repeats it.
        completeness = assess_quality(
            e.deidentified_data or {}, e.data_category, e.data_type)
        rows.append(ExtractedDataResponse(
            id=str(e.id),
            data_category=e.data_category,
            data_type=e.data_type,
            extracted_date=e.extracted_date,
            original_year=e.original_year,
            data_quality_score=completeness["score"],
            completeness=completeness["basis"],
            missing_fields=describe_gaps(completeness),
            summary=e.deidentified_data or {},
            origin=provenance_module.describe_for_patient(e.provenance),
        ))
    return rows


@app.get("/api/patient/data-summary", response_model=PatientDataSummary)
async def get_patient_data_summary(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get summary of patient's contributed data"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")
    
    # Get connections
    connections = db.query(MedicalRecordConnection).filter(
        MedicalRecordConnection.patient_id == profile.id
    ).all()
    
    # Get extracted data counts by category
    extracted = db.query(ExtractedMedicalData).filter(
        ExtractedMedicalData.patient_id == profile.id
    ).all()
    
    categories = {}
    for e in extracted:
        categories[e.data_category] = categories.get(e.data_category, 0) + 1
    
    # Completeness against what this platform can actually receive.
    #
    # The list used to include "molecular", which no ingest path produces, and
    # to omit "outcome", which one does. So the number was capped below 100
    # for everyone, permanently, for a category nobody could supply. A person
    # looking at their own contribution read that as a shortfall of theirs.
    # Measuring against an unreachable target is not a high standard, it is a
    # wrong measurement.
    expected_categories = ["demographics", "diagnosis", "treatment",
                           "lab_results", "outcome"]
    present = [name for name in expected_categories if name in categories]
    completeness = (len(present) / len(expected_categories)) * 100
    
    # Get last sync
    last_sync = None
    for c in connections:
        if c.last_sync and (not last_sync or c.last_sync > last_sync):
            last_sync = c.last_sync
    
    return PatientDataSummary(
        total_records=len(extracted),
        categories=categories,
        last_sync=last_sync,
        completeness_score=min(completeness, 100),
        # What the number is made of, so it can be shown rather than asserted.
        completeness_basis=(
            f"{len(present)} of {len(expected_categories)} kinds of record "
            "are represented. Not yet contributed: " + ", ".join(
                name.replace("_", " ") for name in expected_categories
                if name not in present) + "."
        ) if len(present) < len(expected_categories) else
        "Every kind of record this platform can receive is represented.",
        connections=[
            MedicalConnectionResponse(
                id=str(c.id),
                source_type=c.source_type,
                source_name=c.source_name,
                connection_status=c.connection_status,
                last_sync=c.last_sync,
                records_synced=c.records_synced,
                created_at=c.created_at,
            )
            for c in connections
        ],
    )


@app.delete("/api/patient/connections/{connection_id}")
async def disconnect_medical_records(
    connection_id: str,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Disconnect a medical records source"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")
    
    connection = db.query(MedicalRecordConnection).filter(
        MedicalRecordConnection.id == connection_id,
        MedicalRecordConnection.patient_id == profile.id
    ).first()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")
    
    connection.connection_status = "disconnected"
    db.commit()
    
    return {
        "success": True,
        "message": "Medical records connection has been disconnected.",
    }


# ============== Data Marketplace Endpoints ==============

@app.get("/api/marketplace/products", response_model=List[DataProductSummary])
async def list_products(
    category: Optional[str] = None,
    cancer_type: Optional[str] = None,
    min_patients: int = 0,
    featured_only: bool = False,
    search: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """List data products only after a governed marketplace is enabled."""
    if not DATA_MARKETPLACE_ENABLED:
        return []

    product_repo = DataProductRepository(db)
    products = product_repo.get_all(
        category=category,
        cancer_type=cancer_type,
        featured_only=featured_only,
        search=search,
    )

    # Filter by min patients
    if min_patients > 0:
        products = [p for p in products if (p.patient_count or 0) >= min_patients]

    return [
        DataProductSummary(
            id=str(p.id),
            name=p.name,
            description=p.description,
            cancer_types=p.cancer_types or [],
            patient_count=p.patient_count or 0,
            completeness_score=float(p.completeness_score or 0),
            price_from=float(min(p.pricing_tiers.values())) if p.pricing_tiers else 0,
            is_featured=p.is_featured,
        )
        for p in products
    ]


@app.get("/api/marketplace/products/{product_id}", response_model=DataProductDetail)
async def get_product_detail(product_id: str, db: Session = Depends(get_db)):
    """Get detailed product information"""
    if not DATA_MARKETPLACE_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The dataset marketplace is not available.",
        )

    product_repo = DataProductRepository(db)
    product = product_repo.get_by_id(UUID(product_id))

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    return DataProductDetail(
        id=str(product.id),
        name=product.name,
        description=product.description,
        cancer_types=product.cancer_types or [],
        patient_count=product.patient_count or 0,
        record_count=product.record_count or 0,
        completeness_score=float(product.completeness_score or 0),
        data_categories=product.data_categories or [],
        date_range_start=product.date_range_start,
        date_range_end=product.date_range_end,
        price_from=float(min(product.pricing_tiers.values())) if product.pricing_tiers else 0,
        is_featured=product.is_featured,
        pricing_tiers={k: float(v) for k, v in (product.pricing_tiers or {}).items()},
        category=product.category,
    )


@app.post("/api/marketplace/inquiry")
async def submit_inquiry(
    product_id: str,
    contact: ContactRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Submit inquiry for a data product"""
    if not DATA_MARKETPLACE_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The dataset marketplace is not available.",
        )

    product_repo = DataProductRepository(db)
    product = product_repo.get_by_id(UUID(product_id))

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    submission = ContactSubmission(
        name=contact.name,
        email=contact.email,
        organization=contact.organization,
        message=contact.message,
        interest_type=contact.interest_type,
        submission_type="product_inquiry",
        product_id=str(product.id),
    )
    db.add(submission)
    db.commit()

    return {
        "status": "success",
        "message": "Thank you for your inquiry. Your request has been received for review.",
        "product_name": product.name,
        "inquiry_id": str(submission.id),
    }


# ============== Cohort Builder Endpoints ==============

@app.post("/api/cohort/build", response_model=CohortResult)
async def build_cohort(
    criteria: CohortCriteria,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Count patients matching the criteria, over consented, de-identified records.

    Feasibility is answered from the records patients have actually contributed
    under an active research-data-sharing consent. Below the aggregate cell-size
    floor the count is reported as 0 rather than as a small exact number, so a
    query cannot be narrowed until it isolates one person.
    """
    patient_ids = _consented_patient_ids(db)
    if not patient_ids:
        return CohortResult(
            patient_count=0, data_points=0, diagnosis_count=0,
            treatment_count=0, molecular_count=0,
            available_institutions=[], data_completeness=0.0,
            min_cell_size=MIN_AGGREGATE_CELL_SIZE, suppressed=False,
        )

    records = db.query(ExtractedMedicalData).filter(
        ExtractedMedicalData.patient_id.in_(patient_ids)
    ).all()

    matching = matching_patient_ids(records, criteria)

    matched_records = [r for r in records if str(r.patient_id) in matching]
    patient_count = len(matching)

    # Small-cell suppression: never report a non-zero count below the floor.
    suppressed = 0 < patient_count < MIN_AGGREGATE_CELL_SIZE
    if suppressed:
        return CohortResult(
            patient_count=0, data_points=0, diagnosis_count=0,
            treatment_count=0, molecular_count=0,
            available_institutions=[], data_completeness=0.0,
            min_cell_size=MIN_AGGREGATE_CELL_SIZE, suppressed=True,
            suppression_reason=(
                f"Fewer than {MIN_AGGREGATE_CELL_SIZE} patients match. The exact "
                "count is withheld so a query cannot be narrowed until it "
                "isolates one person."
            ),
        )

    # Differencing: this count clears the floor, but so did the last one. If
    # the two cohorts differ by fewer patients than the floor, subtracting
    # them identifies those patients, and the floor never sees it happen.
    researcher_id = token_data["sub"]
    risk = find_differencing_risk(
        matching,
        recent_history(db, CohortQueryLog, researcher_id),
        threshold=MIN_AGGREGATE_CELL_SIZE,
    )
    if risk:
        audit_logger.info(
            f"AUDIT: differencing_block user={researcher_id} "
            f"prior={risk.prior_query_id} difference={risk.difference}"
        )
        return CohortResult(
            patient_count=0, data_points=0, diagnosis_count=0,
            treatment_count=0, molecular_count=0,
            available_institutions=[], data_completeness=0.0,
            min_cell_size=MIN_AGGREGATE_CELL_SIZE, suppressed=True,
            suppression_reason=risk.message(),
        )

    # Record only what the researcher is actually told. A suppressed query
    # disclosed no set, so it must not constrain their next one.
    db.add(CohortQueryLog(
        user_id=researcher_id,
        patient_set=sorted(matching),
        patient_count=patient_count,
    ))
    prune_history(db, CohortQueryLog, researcher_id)
    db.commit()

    diagnosis_count = sum(1 for r in matched_records if r.data_category == "diagnosis")
    treatment_count = sum(1 for r in matched_records if r.data_category == "treatment")
    molecular_count = sum(1 for r in matched_records if r.data_category == "molecular")

    # Measured completeness: the share of core categories each matching patient
    # actually has, averaged across the cohort.
    core = ("demographics", "diagnosis", "treatment", "lab_results", "outcome")
    per_patient: Dict[str, set] = {pid: set() for pid in matching}
    for record in matched_records:
        per_patient[str(record.patient_id)].add(record.data_category)
    completeness = (
        sum(len(cats & set(core)) / len(core) for cats in per_patient.values()) / patient_count
        if patient_count else 0.0
    )

    # Records arrive patient-mediated, so we cannot attribute a cohort to source
    # institutions. Report the directory of sites a study can be filed with, and
    # let the caller label it as such rather than as contributors.
    institution_names = [inst.name for inst in servable_institutions(db).all()]

    releasable, releasability_note = releasability_preview(
        records, matching, criteria.model_dump())

    return CohortResult(
        patient_count=patient_count,
        data_points=len(matched_records),
        diagnosis_count=diagnosis_count,
        treatment_count=treatment_count,
        molecular_count=molecular_count,
        available_institutions=institution_names,
        data_completeness=round(completeness, 3),
        min_cell_size=MIN_AGGREGATE_CELL_SIZE,
        suppressed=False,
        releasable=releasable,
        releasability_note=releasability_note,
    )


@app.get("/api/cohort/variables")
async def get_cohort_variables(
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Inventory of variables carried by acknowledged synthetic test profiles.

    Completeness is measured, not estimated: for each field it is the share of
    synthetic profiles that carry a non-empty value for that field. Fields
    below the aggregate cell-size floor are withheld so a variable held by a
    handful of people cannot itself become an identifier.
    """
    patient_ids = _consented_patient_ids(db)
    total_patients = len(patient_ids)
    if total_patients == 0:
        return {"total_patients": 0, "categories": [], "min_cell_size": MIN_AGGREGATE_CELL_SIZE}

    rows = db.query(
        ExtractedMedicalData.data_category,
        ExtractedMedicalData.patient_id,
        ExtractedMedicalData.deidentified_data,
    ).filter(ExtractedMedicalData.patient_id.in_(patient_ids)).all()

    # category -> field -> set of patients carrying a value for that field
    holders: Dict[str, Dict[str, set]] = {}
    for category, patient_id, payload in rows:
        if not isinstance(payload, dict):
            continue
        fields = holders.setdefault(category, {})
        for field, value in payload.items():
            if value is None or value == "" or value == []:
                continue
            fields.setdefault(field, set()).add(str(patient_id))

    categories = []
    suppressed = 0
    for category in sorted(holders):
        variables = []
        for field in sorted(holders[category]):
            count = len(holders[category][field])
            if count < MIN_AGGREGATE_CELL_SIZE:
                suppressed += 1
                continue
            variables.append({
                "id": f"{category}.{field}",
                "label": field.replace("_", " ").title(),
                "patients_with_data": count,
                "completeness": round(100 * count / total_patients),
            })
        if variables:
            categories.append({"category": category, "variables": variables})

    return {
        "total_patients": total_patients,
        "categories": categories,
        "suppressed_variables": suppressed,
        "min_cell_size": MIN_AGGREGATE_CELL_SIZE,
    }


@app.post("/api/cohort/save")
async def save_cohort(
    request: SaveCohortRequest,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Save a cohort for later use"""
    cohort_repo = CohortRepository(db)

    # Build cohort first to get count
    criteria_dict = request.criteria.model_dump(mode="json")
    result = await build_cohort(request.criteria, token_data, db)

    # Save cohort
    cohort = cohort_repo.save_cohort(
        user_id=UUID(token_data["sub"]),
        name=request.name,
        description=request.description,
        criteria=criteria_dict,
        patient_count=result.patient_count,
    )

    return {
        "id": str(cohort.id),
        "cohort_id": str(cohort.id),
        "name": cohort.name,
        "patient_count": cohort.patient_count,
        "criteria": criteria_dict,
        "created_at": cohort.created_at.isoformat(),
    }


@app.get("/api/cohort/saved")
async def get_saved_cohorts(
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get user's saved cohorts"""
    cohort_repo = CohortRepository(db)
    cohorts = cohort_repo.get_user_cohorts(UUID(token_data["sub"]))

    return [
        {
            "id": str(c.id),
            "name": c.name,
            "description": c.description,
            "patient_count": c.patient_count,
            "criteria": c.criteria,
            "created_at": c.created_at.isoformat(),
        }
        for c in cohorts
    ]


@app.get("/api/cohort/{cohort_id}/summary")
async def get_cohort_summary(
    cohort_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get summary statistics for a cohort"""
    cohort = db.query(ResearchCohort).filter(
        ResearchCohort.id == cohort_id, ResearchCohort.user_id == token_data["sub"]
    ).first()
    if not cohort:
        raise HTTPException(status_code=404, detail="Cohort not found")
    result = await build_cohort(CohortCriteria.model_validate(cohort.criteria), token_data, db)
    return {**result.model_dump(), "cohort_id": str(cohort.id), "name": cohort.name, "criteria": cohort.criteria}



# ============== Study & Regulatory Endpoints ==============

@app.post("/api/researcher/studies", response_model=StudyResponse)
async def create_study(
    request: CreateStudyRequest,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Create a new research study"""
    user_id = token_data["sub"]
    
    # Get cohort patient count if cohort_id provided
    patient_count = 0
    if request.cohort_id:
        cohort = db.query(ResearchCohort).filter(
            ResearchCohort.id == request.cohort_id, ResearchCohort.user_id == user_id
        ).first()
        if not cohort:
            raise HTTPException(status_code=404, detail="Cohort not found")
        patient_count = cohort.patient_count or 0
    if request.is_recruiting and not PATIENT_STUDY_ENROLLMENT_ENABLED:
        raise HTTPException(status_code=403, detail="Study enrollment is closed in this deployment")
    
    study = Study(
        user_id=user_id,
        cohort_id=request.cohort_id,
        name=request.name,
        description=request.description,
        principal_investigator=request.principal_investigator,
        patient_count=patient_count,
        selected_variables=request.selected_variables,
        is_recruiting=request.is_recruiting,
        eligibility_summary=request.eligibility_summary,
        status="draft",
    )
    db.add(study)
    db.commit()
    db.refresh(study)

    return StudyResponse(
        id=str(study.id),
        name=study.name,
        description=study.description,
        status=study.status,
        patient_count=study.patient_count,
        created_at=study.created_at,
        regulatory_status={},
        is_recruiting=study.is_recruiting,
        eligibility_summary=study.eligibility_summary,
        enrolled_count=0,
    )


@app.get("/api/researcher/analytics")
async def get_research_analytics(
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db),
):
    """Aggregate de-identified data from patients with current sharing consent."""
    return _compute_analytics(db, _consented_patient_ids(db))


def _compute_analytics(db: Session, patient_ids: List[str]) -> Dict[str, Any]:
    """Build consent-gated, small-cell-suppressed aggregates for a patient set."""
    empty_payload = {
        "total_patients": 0,
        "total_records": 0,
        "records_by_category": {},
        "diagnoses": [],
        "treatments": [],
        "age_bands": {},
        "sex": {},
        "responses": [],
        "vital_status": {},
        "min_cell_size": MIN_AGGREGATE_CELL_SIZE,
        "suppressed_groups": 0,
    }
    if not patient_ids:
        return empty_payload

    records = db.query(ExtractedMedicalData).filter(
        ExtractedMedicalData.patient_id.in_(patient_ids)
    ).all()

    records_by_category: Dict[str, int] = {}
    diagnoses: Dict[str, set] = {}
    treatments: Dict[str, set] = {}
    age_bands: Dict[str, set] = {}
    sex: Dict[str, set] = {}
    responses: Dict[str, set] = {}
    vital_status: Dict[str, set] = {}

    for record in records:
        category = record.data_category
        records_by_category[category] = records_by_category.get(category, 0) + 1

        data = record.deidentified_data
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        if not isinstance(data, dict):
            continue

        patient_id = str(record.patient_id)
        if category == "diagnosis":
            label = data.get("display") or data.get("cancer_type") or "Unknown"
            diagnoses.setdefault(str(label), set()).add(patient_id)
        elif category == "treatment":
            label = data.get("medication") or data.get("procedure") or data.get("regimen") or "Unknown"
            treatments.setdefault(str(label), set()).add(patient_id)
        elif category == "demographics":
            age_band = data.get("age_band") or data.get("age_range")
            if age_band:
                age_bands.setdefault(str(age_band), set()).add(patient_id)
            sex_value = data.get("sex")
            if sex_value:
                sex.setdefault(str(sex_value), set()).add(patient_id)
        elif category == "outcome":
            response = data.get("response")
            if response:
                responses.setdefault(str(response), set()).add(patient_id)
            status = data.get("vital_status")
            if status:
                vital_status.setdefault(str(status), set()).add(patient_id)

    def suppress(groups: Dict[str, set]) -> tuple[Dict[str, int], int]:
        counts = {label: len(patient_set) for label, patient_set in groups.items()}
        visible = {
            label: count
            for label, count in counts.items()
            if count >= MIN_AGGREGATE_CELL_SIZE
        }
        return visible, len(counts) - len(visible)

    visible_diagnoses, suppressed_diagnoses = suppress(diagnoses)
    visible_treatments, suppressed_treatments = suppress(treatments)
    visible_age_bands, suppressed_age_bands = suppress(age_bands)
    visible_sex, suppressed_sex = suppress(sex)
    visible_responses, suppressed_responses = suppress(responses)
    visible_vital_status, suppressed_vital_status = suppress(vital_status)

    def ranked_groups(groups: Dict[str, int]) -> List[Dict[str, Any]]:
        return [
            {"label": label, "patient_count": count}
            for label, count in sorted(groups.items(), key=lambda item: (-item[1], item[0]))[:20]
        ]

    return {
        "total_patients": len(patient_ids),
        "total_records": len(records),
        "records_by_category": dict(sorted(records_by_category.items())),
        "diagnoses": ranked_groups(visible_diagnoses),
        "treatments": ranked_groups(visible_treatments),
        "age_bands": dict(sorted(visible_age_bands.items())),
        "sex": dict(sorted(visible_sex.items())),
        "responses": ranked_groups(visible_responses),
        "vital_status": dict(sorted(visible_vital_status.items())),
        "min_cell_size": MIN_AGGREGATE_CELL_SIZE,
        "suppressed_groups": (
            suppressed_diagnoses
            + suppressed_treatments
            + suppressed_age_bands
            + suppressed_sex
            + suppressed_responses
            + suppressed_vital_status
        ),
    }


@app.get("/api/researcher/studies/{study_id}/analytics")
async def get_study_analytics(
    study_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db),
):
    """Aggregate outcomes for a study's enrolled, consented participants.
    Restricted to the study PI and accepted collaborators."""
    require_study_access(db, study_id, token_data["sub"])

    now = datetime.utcnow()
    rows = db.query(PatientProfile.id).join(
        StudyEnrollment, StudyEnrollment.patient_id == PatientProfile.id,
    ).join(
        Consent, Consent.patient_id == PatientProfile.id,
    ).filter(
        StudyEnrollment.study_id == study_id,
        StudyEnrollment.status == "enrolled",
        Consent.consent_type == "research_data_sharing",
        Consent.status == "active",
        or_(Consent.expires_at == None, Consent.expires_at > now),
    ).distinct().all()
    patient_ids = [str(pid) for (pid,) in rows]

    return _compute_analytics(db, patient_ids)


@app.get("/api/researcher/studies")
async def get_researcher_studies(
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get all studies for the current researcher"""
    user_id = token_data["sub"]
    
    studies = db.query(Study).filter(Study.user_id == user_id).order_by(Study.created_at.desc()).all()
    
    result = []
    for study in studies:
        # Get regulatory status
        submissions = db.query(RegulatorySubmission).filter(
            RegulatorySubmission.study_id == study.id
        ).all()
        
        reg_status = {}
        for sub in submissions:
            key = sub.document_type
            if sub.institution_id:
                inst = db.query(Institution).filter(Institution.id == sub.institution_id).first()
                if inst:
                    key = f"{sub.document_type}_{inst.name}"
            reg_status[key] = sub.status
        
        result.append({
            "id": str(study.id),
            "name": study.name,
            "description": study.description,
            "status": study.status,
            "patient_count": study.patient_count,
            "created_at": study.created_at.isoformat(),
            "regulatory_status": reg_status,
            "is_recruiting": study.is_recruiting,
            "eligibility_summary": study.eligibility_summary,
            "enrolled_count": get_enrolled_count(db, study.id),
        })

    return result


@app.get("/api/researcher/studies/{study_id}")
async def get_study_detail(
    study_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get detailed study information including regulatory status (PI or collaborator only)"""
    study = require_study_access(db, study_id, token_data["sub"])

    # Get all regulatory submissions
    submissions = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.study_id == study_id
    ).all()
    
    regulatory_items = []
    for sub in submissions:
        inst_name = None
        if sub.institution_id:
            inst = db.query(Institution).filter(Institution.id == sub.institution_id).first()
            if inst:
                inst_name = inst.name
        
        regulatory_items.append({
            "id": str(sub.id),
            "document_type": sub.document_type,
            "status": sub.status,
            "protocol_number": sub.protocol_number,
            "institution_name": inst_name,
            "submitted_at": sub.submitted_at.isoformat() if sub.submitted_at else None,
            "approved_at": sub.approved_at.isoformat() if sub.approved_at else None,
            "expires_at": sub.expires_at.isoformat() if sub.expires_at else None,
            "document_url": sub.document_url,
        })
    
    # Get extraction jobs
    jobs = db.query(ExtractionJob).filter(ExtractionJob.study_id == study_id).all()
    extraction_jobs = [
        {
            "id": str(job.id),
            "job_name": job.job_name,
            "status": job.status,
            "patient_count": job.patient_count,
            "variable_count": job.variable_count,
            "output_format": job.output_format,
            "estimated_completion": job.estimated_completion.isoformat() if job.estimated_completion else None,
            "download_url": job.download_url,
            "error_message": job.error_message,
            "disclosure_risk": job.disclosure_risk,
            "created_at": job.created_at.isoformat(),
        }
        for job in jobs
    ]
    
    return {
        "id": str(study.id),
        "name": study.name,
        "description": study.description,
        "status": study.status,
        "principal_investigator": study.principal_investigator,
        "patient_count": study.patient_count,
        "selected_variables": study.selected_variables,
        "created_at": study.created_at.isoformat(),
        "regulatory": regulatory_items,
        "extraction_jobs": extraction_jobs,
        "is_recruiting": study.is_recruiting,
        "eligibility_summary": study.eligibility_summary,
        "enrolled_count": get_enrolled_count(db, study.id),
    }


@app.post("/api/regulatory/submit")
async def submit_regulatory(
    request: CreateRegulatoryRequest,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Submit a regulatory document (IRB protocol, DUA, or reliance agreement)"""
    study = require_study_access(db, request.study_id, token_data["sub"])

    # Generate protocol number for IRB
    protocol_number = None
    if request.document_type == "irb_protocol":
        protocol_number = f"HDB-{datetime.utcnow().year}-{str(uuid.uuid4())[:8].upper()}"
    
    submission = RegulatorySubmission(
        study_id=request.study_id,
        institution_id=request.institution_id,
        document_type=request.document_type,
        status="submitted",
        protocol_number=protocol_number,
        submitted_at=datetime.utcnow(),
    )
    db.add(submission)
    
    # Update study status
    if study.status == "draft":
        study.status = "pending_approval"
    
    db.commit()
    db.refresh(submission)
    
    return {
        "success": True,
        "submission_id": str(submission.id),
        "document_type": submission.document_type,
        "status": submission.status,
        "protocol_number": submission.protocol_number,
        "message": f"{request.document_type.replace('_', ' ').title()} submitted successfully.",
    }


@app.post("/api/regulatory/{submission_id}/approve")
async def approve_regulatory(
    submission_id: str,
    token_data: Dict = Depends(require_role("admin", "institution")),
    db: Session = Depends(get_db)
):
    """Approve a regulatory submission (admin/institution reviewers only)"""
    submission = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.id == submission_id
    ).first()
    
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found")

    reviewer = db.query(User).filter(User.id == token_data["sub"]).first()

    # An institution reviewer may only act on their own institution's
    # submissions. Platform admins are not institution-scoped.
    if reviewer.user_type == "institution":
        if not reviewer.institution_id:
            raise HTTPException(
                status_code=403,
                detail="Reviewer is not linked to an institution",
            )
        if submission.institution_id != reviewer.institution_id:
            raise HTTPException(
                status_code=403,
                detail="Submission belongs to another institution",
            )

    # Separation of duties: nobody approves the study they run.
    if submission.study_id:
        submitting_study = db.query(Study).filter(
            Study.id == submission.study_id
        ).first()
        if submitting_study and submitting_study.user_id == str(reviewer.id):
            raise HTTPException(
                status_code=403,
                detail="You cannot approve a submission for your own study",
            )

    if submission.status == "approved":
        raise HTTPException(status_code=409, detail="Submission is already approved")

    submission.status = "approved"
    submission.approved_at = datetime.utcnow()
    # Record the population this approval covers. A reviewer approves a study
    # of particular people; without this the cohort could be redefined
    # afterwards and the approval would silently travel with it.
    submission.approved_cohort_digest = study_cohort_digest(db, submission.study_id)
    
    # Set expiration (1 year for IRB, 2 years for DUA)
    if submission.document_type == "irb_protocol":
        submission.expires_at = datetime.utcnow() + timedelta(days=365)
    elif submission.document_type == "dua":
        submission.expires_at = datetime.utcnow() + timedelta(days=730)
    
    # Check if all required approvals are complete
    study = db.query(Study).filter(Study.id == submission.study_id).first()
    if study:
        all_submissions = db.query(RegulatorySubmission).filter(
            RegulatorySubmission.study_id == study.id
        ).all()
        
        all_approved = all(s.status in ["approved", "signed"] for s in all_submissions)
        if all_approved and len(all_submissions) >= 2:  # At least IRB and DUA
            study.status = "approved"
    
    db.commit()
    
    return {
        "success": True,
        "message": "Submission approved.",
        "expires_at": submission.expires_at.isoformat() if submission.expires_at else None,
    }


@app.post("/api/regulatory/{submission_id}/submit")
async def submit_draft_regulatory(
    submission_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Advance a draft regulatory document to submitted (study PI only)"""
    submission = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.id == submission_id
    ).first()

    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found")

    if not submission.study_id:
        raise HTTPException(status_code=400, detail="Institution-level agreements are managed by the institution")

    study = db.query(Study).filter(Study.id == submission.study_id).first()
    if not study or study.user_id != token_data["sub"]:
        raise HTTPException(status_code=403, detail="Only the study PI can submit regulatory documents")

    if submission.status != "draft":
        raise HTTPException(status_code=400, detail=f"Submission is already {submission.status}")

    submission.status = "submitted"
    submission.submitted_at = datetime.utcnow()
    if study.status == "draft":
        study.status = "pending_approval"
    db.commit()

    return {
        "success": True,
        "submission_id": str(submission.id),
        "status": submission.status,
        "message": f"{submission.document_type.replace('_', ' ').title()} submitted for review.",
    }


# ============== Multi-Site Study Endpoints ==============

def build_site_documents(db: Session, study_id: str) -> Dict[str, List[RegulatorySubmission]]:
    """Group a study's regulatory submissions by institution (None key = central)"""
    submissions = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.study_id == study_id
    ).all()
    grouped: Dict[str, List[RegulatorySubmission]] = {}
    for sub in submissions:
        grouped.setdefault(sub.institution_id, []).append(sub)
    return grouped


def submission_to_response(db: Session, sub: RegulatorySubmission) -> RegulatorySubmissionResponse:
    inst_name = None
    if sub.institution_id:
        inst = db.query(Institution).filter(Institution.id == sub.institution_id).first()
        inst_name = inst.name if inst else None
    return RegulatorySubmissionResponse(
        id=str(sub.id),
        document_type=sub.document_type,
        status=sub.status,
        protocol_number=sub.protocol_number,
        institution_name=inst_name,
        submitted_at=sub.submitted_at,
        approved_at=sub.approved_at,
        expires_at=sub.expires_at,
    )


@app.post("/api/researcher/studies/{study_id}/sites", response_model=StudySiteResponse)
async def add_study_site(
    study_id: str,
    request: AddStudySiteRequest,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Add a participating institution (site) to a study.
    Creates the site's reliance agreement and DUA as drafts, and ensures a
    central IRB protocol submission exists for the study."""
    study = db.query(Study).filter(Study.id == study_id).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")

    if study.user_id != token_data["sub"]:
        raise HTTPException(status_code=403, detail="Only the study PI can add sites")

    institution = db.query(Institution).filter(
        Institution.id == request.institution_id,
        Institution.is_active == True,
    ).first()
    if not institution:
        raise HTTPException(status_code=404, detail="Institution not found")

    existing = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.study_id == study_id,
        RegulatorySubmission.institution_id == request.institution_id,
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="This institution is already a site on this study")

    # Ensure the study has a central (single IRB of record) protocol submission
    central_irb = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.study_id == study_id,
        RegulatorySubmission.document_type == "irb_protocol",
        RegulatorySubmission.institution_id == None,
    ).first()
    if not central_irb:
        db.add(RegulatorySubmission(
            study_id=study_id,
            institution_id=None,
            document_type="irb_protocol",
            status="draft",
            protocol_number=f"HDB-{datetime.utcnow().year}-{str(uuid.uuid4())[:8].upper()}",
        ))

    site_docs = [
        RegulatorySubmission(
            study_id=study_id,
            institution_id=request.institution_id,
            document_type=doc_type,
            status="draft",
        )
        for doc_type in ("reliance_agreement", "dua")
    ]
    for doc in site_docs:
        db.add(doc)
    db.commit()

    return StudySiteResponse(
        institution_id=str(institution.id),
        institution_name=institution.name,
        city=institution.city,
        state=institution.state,
        documents=[submission_to_response(db, d) for d in site_docs],
    )


@app.get("/api/researcher/studies/{study_id}/sites")
async def get_study_sites(
    study_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get a study's central IRB status and all participating sites with
    their regulatory document statuses (PI or collaborator only)"""
    require_study_access(db, study_id, token_data["sub"])

    grouped = build_site_documents(db, study_id)

    central = [submission_to_response(db, s) for s in grouped.pop(None, [])]

    sites = []
    for institution_id, docs in grouped.items():
        institution = db.query(Institution).filter(Institution.id == institution_id).first()
        sites.append({
            "institution_id": str(institution_id),
            "institution_name": institution.name if institution else "Unknown institution",
            "city": institution.city if institution else None,
            "state": institution.state if institution else None,
            "documents": [submission_to_response(db, d) for d in docs],
        })

    return {"central": central, "sites": sites}


@app.get("/api/researcher/collaborations", response_model=List[CollaborationResponse])
async def get_researcher_collaborations(
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Studies shared with the current researcher as a collaborator
    (cross-institution collaborations)"""
    collaborations = db.query(StudyCollaborator).filter(
        StudyCollaborator.user_id == token_data["sub"],
        StudyCollaborator.status == "accepted",
    ).order_by(StudyCollaborator.created_at.desc()).all()

    result = []
    for collab in collaborations:
        study = db.query(Study).filter(Study.id == collab.study_id).first()
        if not study:
            continue
        pi = db.query(User).filter(User.id == study.user_id).first()
        site_count = db.query(
            func.count(func.distinct(RegulatorySubmission.institution_id))
        ).filter(
            RegulatorySubmission.study_id == study.id,
            RegulatorySubmission.institution_id != None,
        ).scalar() or 0
        result.append(CollaborationResponse(
            study_id=str(study.id),
            study_name=study.name,
            description=study.description,
            pi_name=pi.name if pi else study.principal_investigator,
            pi_organization=pi.organization if pi else None,
            my_role=collab.role,
            status=study.status,
            site_count=site_count,
            accepted_at=collab.accepted_at,
        ))
    return result


@app.post("/api/extraction/create")
async def create_extraction_job(
    request: ExtractionJobRequest,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Create a data extraction job"""
    study = require_export_access(db, request.study_id, token_data["sub"])
    
    require_current_export_approvals(db, request.study_id)
    inventory = await get_cohort_variables(token_data, db)
    available_variables = {v["id"] for category in inventory["categories"] for v in category["variables"]}
    requested_variables = list(dict.fromkeys(request.variables))
    if not set(requested_variables).issubset(available_variables):
        raise HTTPException(status_code=422, detail="Select available variables using their category.field IDs")

    # Create extraction job
    job_name = f"extract_{study.name.lower().replace(' ', '_')}_{datetime.utcnow().strftime('%Y%m%d')}"
    estimated_completion = datetime.utcnow()
    
    job = ExtractionJob(
        study_id=request.study_id,
        job_name=job_name,
        status="queued",
        patient_count=study.patient_count,
        variable_count=len(requested_variables),
        selected_variables=requested_variables,
        include_year=request.include_year,
        output_format=request.output_format,
        deidentification_level=request.deidentification_level,
        estimated_completion=estimated_completion,
    )
    db.add(job)
    
    # Update study status
    study.status = "active"
    
    db.commit()
    db.refresh(job)
    process_extraction_job(db, job, study, token_data["sub"])
    db.refresh(job)

    failed = job.status == "failed"
    # A held extract is neither a success nor a failure, and calling it either
    # misleads the requester. It is not ready, and nobody is waiting on them.
    held = job.status == "held_for_review"
    return {
        "success": not failed and not held,
        "job_id": str(job.id),
        "job_name": job.job_name,
        "status": job.status,
        "patient_count": job.patient_count,
        "variable_count": job.variable_count,
        "estimated_completion": estimated_completion.isoformat(),
        "download_url": job.download_url,
        "message": (
            job.error_message
            if failed or held
            else "Extraction job completed. Data is ready for download."
        ),
        "held_for_review": held,
    }


@app.get("/api/extraction/jobs")
async def get_extraction_jobs(
    study_id: Optional[str] = Query(None),
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get extraction jobs for studies the current user can access"""
    user_id = token_data["sub"]

    if study_id:
        require_study_access(db, study_id, user_id)
        study_ids = [study_id]
    else:
        owned_studies = db.query(Study).filter(Study.user_id == user_id).all()
        collaborations = db.query(StudyCollaborator).filter(
            StudyCollaborator.user_id == user_id,
            StudyCollaborator.status == "accepted",
        ).all()
        study_ids = list({str(s.id) for s in owned_studies} | {str(c.study_id) for c in collaborations})

    if not study_ids:
        return []

    jobs = db.query(ExtractionJob).filter(
        ExtractionJob.study_id.in_(study_ids)
    ).order_by(ExtractionJob.created_at.desc()).all()
    
    return [
        {
            "id": str(job.id),
            "job_name": job.job_name,
            "status": job.status,
            "patient_count": job.patient_count,
            "variable_count": job.variable_count,
            "output_format": job.output_format,
            "estimated_completion": job.estimated_completion.isoformat() if job.estimated_completion else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "download_url": job.download_url,
            "error_message": job.error_message,
            "disclosure_risk": job.disclosure_risk,
            "created_at": job.created_at.isoformat(),
        }
        for job in jobs
    ]


@app.get("/api/extraction/jobs/{job_id}/download")
async def download_extraction_job(
    job_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Download a completed extraction job CSV"""
    job = db.query(ExtractionJob).filter(ExtractionJob.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Extraction job not found")

    study = require_export_access(db, job.study_id, token_data["sub"])
    require_current_export_approvals(db, job.study_id)

    if job.status != "completed" or job.result_csv is None:
        raise HTTPException(status_code=400, detail="Extraction job is not ready for download")
    if job.download_expires_at and job.download_expires_at < datetime.utcnow():
        raise HTTPException(status_code=410, detail="Extraction job download has expired")

    current_records = eligible_export_records(db, study)
    current_ids = {str(record.id) for record in current_records}
    if job.source_record_ids is None or not set(job.source_record_ids).issubset(current_ids):
        raise HTTPException(status_code=410, detail="Data access changed since this extract was created. Run a new extract.")

    # Record that the data actually left. Building an extract and handing it
    # over are different events, and only the second creates an obligation to
    # the patients in it.
    now = datetime.utcnow()
    release = db.query(DataRelease).filter(DataRelease.job_id == str(job.id)).first()
    if release:
        release.download_count = (release.download_count or 0) + 1
        release.last_downloaded_at = now
        if release.first_downloaded_at is None:
            release.first_downloaded_at = now
    for patient_id in (job.source_patient_ids or []):
        db.add(DataAccessLog(
            user_id=token_data["sub"], patient_id=patient_id,
            access_type="research_export_download",
            data_type="extracted_medical_data",
            purpose=f"Download of extract for study: {study.name}",
            query_hash=job.id,
        ))
    db.commit()

    filename = re.sub(r'[^A-Za-z0-9._-]', '_', job.job_name or "extract") + ".csv"
    return Response(
        content=job.result_csv,
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            # Lets the recipient verify the file matches the release record.
            "X-Content-Digest": f"sha256={release.content_digest}" if release else "",
        },
    )


@app.get("/api/emr/connections")
async def get_emr_connections(
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Get all EMR connections and their status"""
    connections = db.query(EMRConnection).all()
    
    result = []
    for conn in connections:
        inst = db.query(Institution).filter(Institution.id == conn.institution_id).first()
        result.append({
            "id": str(conn.id),
            "institution_name": inst.name if inst else "Unknown",
            "emr_vendor": conn.emr_vendor,
            "connection_type": conn.connection_type,
            "status": conn.status,
            "last_sync": conn.last_sync.isoformat() if conn.last_sync else None,
            "patient_count": conn.patient_count,
            "data_completeness_score": conn.data_completeness_score,
        })
    
    return result


@app.get("/api/institutions")
async def get_institutions(
    db: Session = Depends(get_db)
):
    """Sites a study can be filed with. Public, so it must never overstate."""
    institutions = servable_institutions(db).all()
    
    return [
        {
            "id": str(inst.id),
            "name": inst.name,
            "type": inst.type,
            "city": inst.city,
            "state": inst.state,
            "emr_system": inst.emr_system,
        }
        for inst in institutions
    ]


# ============== Collaboration Endpoints ==============

@app.get("/api/study/{study_id}/team")
async def get_study_team(
    study_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get all collaborators on a study (PI or collaborator only)"""
    require_study_access(db, study_id, token_data["sub"])

    collaborators = db.query(StudyCollaborator).filter(
        StudyCollaborator.study_id == study_id
    ).all()
    
    result = []
    for collab in collaborators:
        user_info = None
        if collab.user_id:
            user = db.query(User).filter(User.id == collab.user_id).first()
            if user:
                user_info = {"name": user.name, "email": user.email, "organization": user.organization}
        
        result.append({
            "id": str(collab.id),
            "email": collab.email,
            "role": collab.role,
            "status": collab.status,
            "permissions": collab.permissions,
            "user": user_info,
            "invited_at": collab.invited_at.isoformat() if collab.invited_at else None,
            "accepted_at": collab.accepted_at.isoformat() if collab.accepted_at else None,
        })
    
    return result


@app.post("/api/study/{study_id}/invite")
async def invite_collaborator(
    study_id: str,
    email: EmailStr,
    role: Literal['co_investigator', 'analyst', 'statistician'],
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Invite a collaborator to a study"""
    study = db.query(Study).filter(Study.id == study_id).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")
    
    # Check if user is PI
    if study.user_id != token_data["sub"]:
        raise HTTPException(status_code=403, detail="Only the PI can invite collaborators")
    
    email = str(email).strip().lower()
    inviter = db.query(User).filter(User.id == token_data['sub']).first()
    if inviter.email.lower() == email:
        raise HTTPException(status_code=400, detail='The study owner already has access')
    # Check if already invited
    existing = db.query(StudyCollaborator).filter(
        StudyCollaborator.study_id == study_id,
        func.lower(StudyCollaborator.email) == email
    ).first()
    
    if existing:
        raise HTTPException(status_code=400, detail="This email has already been invited")
    
    # Set permissions based on role
    permissions = {}
    if role == "co_investigator":
        permissions = {"data_access": True, "run_queries": True, "export": True, "edit_study": False}
    elif role == "analyst":
        permissions = {"data_access": True, "run_queries": True, "export": False, "edit_study": False}
    elif role == "statistician":
        permissions = {"data_access": True, "run_queries": True, "export": True, "edit_study": False}
    
    # Check if user exists
    user = db.query(User).filter(func.lower(User.email) == email).first()
    if user and user.user_type not in ('researcher', 'admin'):
        raise HTTPException(status_code=400, detail='Collaborator must have a research account')
    
    collaborator = StudyCollaborator(
        study_id=study_id,
        user_id=str(user.id) if user else None,
        email=email,
        role=role,
        status="invited",
        permissions=permissions,
        accepted_at=None,
    )
    db.add(collaborator)
    db.commit()
    
    return {
        "success": True,
        "collaborator_id": str(collaborator.id),
        "status": collaborator.status,
        "message": "Invitation recorded. No email was sent; ask the collaborator to open their HealthDB collaboration inbox.",
    }


@app.get('/api/researcher/invitations')
async def list_research_invitations(
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == token_data['sub']).first()
    rows = db.query(StudyCollaborator).filter(
        func.lower(StudyCollaborator.email) == user.email.lower(),
        StudyCollaborator.status == 'invited',
    ).all()
    result = []
    for invitation in rows:
        study = db.query(Study).filter(Study.id == invitation.study_id).first()
        if study:
            result.append({'id': str(invitation.id), 'study_name': study.name,
                           'role': invitation.role, 'status': invitation.status})
    return result


@app.post('/api/researcher/invitations/{invitation_id}/respond')
async def respond_research_invitation(
    invitation_id: str,
    decision: Literal['accept', 'decline'],
    token_data: Dict = Depends(require_role('researcher')),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == token_data['sub']).first()
    invitation = db.query(StudyCollaborator).filter(
        StudyCollaborator.id == invitation_id,
        func.lower(StudyCollaborator.email) == user.email.lower(),
    ).first()
    if not invitation:
        raise HTTPException(status_code=404, detail='Invitation not found')
    if invitation.status != 'invited':
        raise HTTPException(status_code=409, detail='Invitation already answered')
    invitation.user_id = user.id
    invitation.status = 'accepted' if decision == 'accept' else 'declined'
    invitation.accepted_at = datetime.utcnow() if decision == 'accept' else None
    db.commit()
    return {'status': invitation.status}


@app.post("/api/study/{study_id}/comments")
async def add_study_comment(
    study_id: str,
    content: str,
    parent_id: Optional[str] = None,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Add a comment to a study discussion (PI or collaborator only)"""
    require_study_access(db, study_id, token_data["sub"])

    comment = StudyComment(
        study_id=study_id,
        user_id=token_data["sub"],
        parent_id=parent_id,
        content=content,
    )
    db.add(comment)
    db.commit()
    db.refresh(comment)
    
    return {
        "success": True,
        "comment_id": str(comment.id),
        "created_at": comment.created_at.isoformat(),
    }


@app.get("/api/study/{study_id}/comments")
async def get_study_comments(
    study_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Get all comments on a study (PI or collaborator only)"""
    require_study_access(db, study_id, token_data["sub"])

    comments = db.query(StudyComment).filter(
        StudyComment.study_id == study_id
    ).order_by(StudyComment.created_at.desc()).all()
    
    result = []
    for comment in comments:
        user = db.query(User).filter(User.id == comment.user_id).first()
        result.append({
            "id": str(comment.id),
            "content": comment.content,
            "parent_id": comment.parent_id,
            "is_resolved": comment.is_resolved,
            "user": {"name": user.name if user else "Unknown", "email": user.email if user else None},
            "created_at": comment.created_at.isoformat(),
        })
    
    return result


@app.put("/api/researcher/studies/{study_id}/recruiting", response_model=StudyResponse)
async def update_study_recruiting(
    study_id: str,
    request: UpdateRecruitingRequest,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """Open or close the study-matching simulation when explicitly enabled."""
    if not PATIENT_STUDY_ENROLLMENT_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Patient study enrollment is not available in the closed pilot.",
        )

    study = db.query(Study).filter(Study.id == study_id).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")

    if study.user_id != token_data["sub"]:
        raise HTTPException(status_code=403, detail="Only the study PI can update recruitment status")

    study.is_recruiting = request.is_recruiting
    if request.eligibility_summary is not None:
        study.eligibility_summary = request.eligibility_summary
    db.commit()
    db.refresh(study)

    return StudyResponse(
        id=str(study.id),
        name=study.name,
        description=study.description,
        status=study.status,
        patient_count=study.patient_count,
        created_at=study.created_at,
        regulatory_status={},
        is_recruiting=study.is_recruiting,
        eligibility_summary=study.eligibility_summary,
        enrolled_count=get_enrolled_count(db, study.id),
    )


@app.get("/api/researcher/studies/{study_id}/participants", response_model=List[StudyParticipantResponse])
async def get_study_participants(
    study_id: str,
    token_data: Dict = Depends(require_researcher_token),
    db: Session = Depends(get_db)
):
    """List patients enrolled in a study. Patients are referenced only by a
    truncated profile id -- researchers see who has opted in, not their identity."""
    study = db.query(Study).filter(Study.id == study_id).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")

    if study.user_id != token_data["sub"]:
        raise HTTPException(status_code=403, detail="Only the study PI can view participants")

    enrollments = db.query(StudyEnrollment).filter(
        StudyEnrollment.study_id == study_id
    ).order_by(StudyEnrollment.created_at.desc()).all()

    return [
        StudyParticipantResponse(
            id=str(e.id),
            patient_ref=f"Patient-{str(e.patient_id)[:8]}",
            status=e.status,
            enrolled_at=e.enrolled_at,
        )
        for e in enrollments
    ]


# ============== Patient-Researcher Study Enrollment ==============

@app.get("/api/studies/available", response_model=List[AvailableStudyResponse])
async def get_available_studies(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """List studies open for patient enrollment"""
    if not PATIENT_STUDY_ENROLLMENT_ENABLED:
        return []

    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    if not has_active_consent(db, profile.id, "clinical_trial_matching"):
        raise HTTPException(
            status_code=403,
            detail="Sign the Clinical Trial Matching consent to browse available studies"
        )

    studies = db.query(Study).filter(Study.is_recruiting == True).order_by(Study.created_at.desc()).all()

    my_enrollments = {
        e.study_id: e for e in db.query(StudyEnrollment).filter(
            StudyEnrollment.patient_id == profile.id
        ).all()
    }

    return [
        AvailableStudyResponse(
            id=str(study.id),
            name=study.name,
            description=study.description,
            eligibility_summary=study.eligibility_summary,
            principal_investigator=study.principal_investigator,
            enrolled_count=get_enrolled_count(db, study.id),
            already_enrolled=bool(
                (enrollment := my_enrollments.get(study.id)) and enrollment.status == "enrolled"
            ),
            created_at=study.created_at,
        )
        for study in studies
    ]


@app.get("/api/patient/studies", response_model=List[StudyEnrollmentResponse])
async def get_patient_studies(
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Get the current patient's study enrollments"""
    if not PATIENT_STUDY_ENROLLMENT_ENABLED:
        return []

    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    enrollments = db.query(StudyEnrollment).filter(
        StudyEnrollment.patient_id == profile.id
    ).order_by(StudyEnrollment.created_at.desc()).all()

    result = []
    for e in enrollments:
        study = db.query(Study).filter(Study.id == e.study_id).first()
        result.append(StudyEnrollmentResponse(
            id=str(e.id),
            study_id=str(e.study_id),
            study_name=study.name if study else "Unknown study",
            status=e.status,
            enrolled_at=e.enrolled_at,
            withdrawn_at=e.withdrawn_at,
        ))
    return result


@app.post("/api/studies/{study_id}/join", response_model=StudyEnrollmentResponse)
async def join_study(
    study_id: str,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Patient opts in to a recruiting study"""
    if not PATIENT_STUDY_ENROLLMENT_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Patient study enrollment is not available in the closed pilot.",
        )

    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    if not has_active_consent(db, profile.id, "clinical_trial_matching"):
        raise HTTPException(
            status_code=403,
            detail="Sign the Clinical Trial Matching consent before joining a study"
        )

    study = db.query(Study).filter(Study.id == study_id, Study.is_recruiting == True).first()
    if not study:
        raise HTTPException(status_code=404, detail="Study not found or not currently recruiting")

    enrollment = db.query(StudyEnrollment).filter(
        StudyEnrollment.study_id == study_id,
        StudyEnrollment.patient_id == profile.id,
    ).first()

    if enrollment and enrollment.status == "enrolled":
        raise HTTPException(status_code=400, detail="You are already enrolled in this study")

    if enrollment:
        enrollment.status = "enrolled"
        enrollment.enrolled_at = datetime.utcnow()
        enrollment.withdrawn_at = None
    else:
        enrollment = StudyEnrollment(
            study_id=study_id,
            patient_id=profile.id,
            status="enrolled",
            enrolled_at=datetime.utcnow(),
        )
        db.add(enrollment)

    # Record the study as it stands, so a later change to it is a question
    # for this person rather than something that happens to them.
    record_consented_scope(db, enrollment, study)

    patient_repo.add_points(profile.id, 25, f"Joined pilot study simulation: {study.name}", "study_enrollment", study_id)
    db.commit()
    db.refresh(enrollment)

    return StudyEnrollmentResponse(
        id=str(enrollment.id),
        study_id=str(study.id),
        study_name=study.name,
        status=enrollment.status,
        enrolled_at=enrollment.enrolled_at,
        withdrawn_at=enrollment.withdrawn_at,
    )


@app.post("/api/studies/{study_id}/leave")
async def leave_study(
    study_id: str,
    token_data: Dict = Depends(require_patient_token),
    db: Session = Depends(get_db)
):
    """Patient withdraws from a study they previously joined"""
    patient_repo = PatientRepository(db)
    profile = patient_repo.get_profile(UUID(token_data["sub"]))
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    enrollment = db.query(StudyEnrollment).filter(
        StudyEnrollment.study_id == study_id,
        StudyEnrollment.patient_id == profile.id,
        StudyEnrollment.status == "enrolled",
    ).first()

    if not enrollment:
        raise HTTPException(status_code=404, detail="You are not currently enrolled in this study")

    enrollment.status = "withdrawn"
    enrollment.withdrawn_at = datetime.utcnow()
    db.commit()

    return {"success": True, "message": "You have withdrawn from this study."}


@app.get("/api/diseases/variable-sets")
async def get_disease_variable_sets(
    db: Session = Depends(get_db)
):
    """Get pre-defined variable sets for diseases"""
    # Check if variable sets exist, if not create defaults
    sets = db.query(DiseaseVariableSet).filter(DiseaseVariableSet.is_active == True).all()
    
    if not sets:
        # Create default disease variable sets
        default_sets = [
            {
                "disease_name": "Multiple Myeloma",
                "icd10_codes": ["C90.0", "C90.1", "C90.2"],
                "core_variables": ["age_at_diagnosis", "sex", "race", "insurance_type"],
                "staging_variables": ["iss_stage", "riss_stage", "bone_lesions", "extramedullary_disease"],
                "molecular_variables": ["del_17p", "t_4_14", "t_14_16", "t_11_14", "gain_1q", "hyperdiploidy"],
                "treatment_variables": ["regimen_name", "line_of_therapy", "start_date", "cycles_completed", "dose_modifications"],
                "outcome_variables": ["best_response", "pfs_months", "os_months", "mrd_status", "time_to_next_treatment"],
            },
            {
                "disease_name": "Diffuse Large B-Cell Lymphoma",
                "icd10_codes": ["C83.3"],
                "core_variables": ["age_at_diagnosis", "sex", "race", "ecog_status"],
                "staging_variables": ["ann_arbor_stage", "ipi_score", "bulk_disease"],
                "molecular_variables": ["cell_of_origin", "bcl2_rearrangement", "myc_rearrangement", "double_hit"],
                "treatment_variables": ["regimen_name", "cycles_completed", "radiation_received"],
                "outcome_variables": ["complete_response", "event_free_survival", "overall_survival"],
            },
            {
                "disease_name": "Acute Myeloid Leukemia",
                "icd10_codes": ["C92.0", "C92.4", "C92.5"],
                "core_variables": ["age_at_diagnosis", "sex", "race", "wbc_at_diagnosis"],
                "staging_variables": ["eln_risk_group", "secondary_aml", "therapy_related"],
                "molecular_variables": ["flt3_itd", "flt3_tkd", "npm1", "idh1", "idh2", "tp53", "runx1"],
                "treatment_variables": ["induction_regimen", "consolidation", "transplant_type"],
                "outcome_variables": ["complete_remission", "relapse", "overall_survival", "relapse_free_survival"],
            },
        ]
        
        for ds in default_sets:
            disease_set = DiseaseVariableSet(**ds)
            db.add(disease_set)
        db.commit()
        
        sets = db.query(DiseaseVariableSet).filter(DiseaseVariableSet.is_active == True).all()
    
    return [
        {
            "id": str(s.id),
            "disease_name": s.disease_name,
            "icd10_codes": s.icd10_codes,
            "core_variables": s.core_variables,
            "staging_variables": s.staging_variables,
            "molecular_variables": s.molecular_variables,
            "treatment_variables": s.treatment_variables,
            "outcome_variables": s.outcome_variables,
        }
        for s in sets
    ]


@app.get("/api/diseases/{disease_name}/variables")
async def get_disease_variables(
    disease_name: str,
    db: Session = Depends(get_db)
):
    """Get variables for a specific disease"""
    disease_set = db.query(DiseaseVariableSet).filter(
        DiseaseVariableSet.disease_name.ilike(f"%{disease_name}%")
    ).first()
    
    if not disease_set:
        raise HTTPException(status_code=404, detail="Disease not found")
    
    # Combine all variables
    all_variables = {
        "demographics": disease_set.core_variables or [],
        "staging": disease_set.staging_variables or [],
        "molecular": disease_set.molecular_variables or [],
        "treatment": disease_set.treatment_variables or [],
        "outcomes": disease_set.outcome_variables or [],
    }
    
    return {
        "disease_name": disease_set.disease_name,
        "icd10_codes": disease_set.icd10_codes,
        "variables": all_variables,
        "total_variable_count": sum(len(v) for v in all_variables.values()),
    }


# ============== Stats & Analytics Endpoints ==============

@app.get("/api/stats/platform")
async def get_platform_stats(db: Session = Depends(get_db)):
    """Get public platform statistics"""
    clinical_repo = ClinicalDataRepository(db)
    stats = clinical_repo.get_platform_stats()

    return {
        "total_patients": stats["total_patients"],
        "total_data_points": stats["total_data_points"],
        "active_studies": stats["active_studies"],
        "partner_institutions": stats["partner_institutions"],
        "cancer_types_covered": stats["cancer_types_covered"],
        "countries": stats.get(
            "countries",
            db.query(Institution.country)
              .filter(Institution.country.isnot(None))
              .distinct().count(),
        ),
    }


@app.get("/api/stats/cancer-types")
async def get_cancer_type_stats(db: Session = Depends(get_db)):
    """Get statistics by cancer type"""
    clinical_repo = ClinicalDataRepository(db)
    stats = clinical_repo.get_cancer_type_stats()

    return stats


# ============== Contact & Support Endpoints ==============

@app.post("/api/contact")
async def submit_contact(
    contact: ContactRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """Submit contact form"""
    submission = ContactSubmission(
        name=contact.name,
        email=contact.email,
        organization=contact.organization,
        message=contact.message,
        interest_type=contact.interest_type,
        submission_type="contact",
    )
    db.add(submission)
    db.commit()

    return {
        "status": "success",
        "message": "Thank you for reaching out. Your request has been received for review.",
        "submission_id": str(submission.id),
    }


# ============== Institution Endpoints ==============

class InstitutionProfileResponse(BaseModel):
    id: str
    name: str
    type: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    emr_system: Optional[str] = None
    is_active: bool = True

class InstitutionAgreementResponse(BaseModel):
    id: str
    document_type: str
    name: Optional[str] = None
    status: str
    counterparty: Optional[str] = None
    signed_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    created_at: datetime

class InstitutionIRBResponse(BaseModel):
    id: str
    protocol_number: Optional[str] = None
    name: str
    status: str
    submitted_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None

class InstitutionCollaborationResponse(BaseModel):
    id: str
    study_name: str
    pi: str
    role: str
    status: str
    patient_contributed: int = 0

@app.get("/api/institution/profile", response_model=InstitutionProfileResponse)
async def get_institution_profile(
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Get institution profile for current user"""
    if not user.institution_id:
        # User is not linked to an Institution row yet; show what we know
        return InstitutionProfileResponse(
            id="unlinked",
            name=user.organization or "Your Institution",
            is_active=True,
        )

    institution = db.query(Institution).filter(Institution.id == user.institution_id).first()
    if not institution:
        raise HTTPException(status_code=404, detail="Institution not found")

    return InstitutionProfileResponse(
        id=institution.id,
        name=institution.name,
        type=institution.type,
        city=institution.city,
        state=institution.state,
        emr_system=institution.emr_system,
        is_active=institution.is_active
    )

@app.get("/api/institution/agreements", response_model=List[InstitutionAgreementResponse])
async def get_institution_agreements(
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Get all agreements for institution (DUAs, BAAs, reliance agreements)"""
    if not user.institution_id:
        return []

    submissions = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.institution_id == user.institution_id,
        RegulatorySubmission.document_type != "irb_protocol",
    ).order_by(RegulatorySubmission.created_at.desc()).all()

    result = []
    for s in submissions:
        study = db.query(Study).filter(Study.id == s.study_id).first() if s.study_id else None
        result.append(InstitutionAgreementResponse(
            id=s.id,
            document_type=s.document_type,
            name=study.name if study else (s.notes or s.protocol_number),
            status=s.status,
            counterparty=study.principal_investigator if study else s.notes,
            signed_at=s.approved_at,
            expires_at=s.expires_at,
            created_at=s.created_at
        ))
    return result

@app.get("/api/institution/irb-protocols", response_model=List[InstitutionIRBResponse])
async def get_institution_irb_protocols(
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Get all IRB protocols for institution"""
    if not user.institution_id:
        return []

    submissions = db.query(RegulatorySubmission).filter(
        RegulatorySubmission.institution_id == user.institution_id,
        RegulatorySubmission.document_type == "irb_protocol"
    ).order_by(RegulatorySubmission.created_at.desc()).all()

    result = []
    for s in submissions:
        study = db.query(Study).filter(Study.id == s.study_id).first() if s.study_id else None
        result.append(InstitutionIRBResponse(
            id=s.id,
            protocol_number=s.protocol_number,
            name=study.name if study else (s.notes or f"Protocol {s.protocol_number}"),
            status=s.status,
            submitted_at=s.submitted_at,
            approved_at=s.approved_at,
            expires_at=s.expires_at
        ))
    return result

@app.get("/api/institution/emr-connections")
async def get_institution_emr_connections(
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Get EMR connections for institution"""
    if not user.institution_id:
        return []

    connections = db.query(EMRConnection).filter(
        EMRConnection.institution_id == user.institution_id
    ).all()

    return [
        {
            "id": c.id,
            "emr_vendor": c.emr_vendor,
            "connection_type": c.connection_type,
            "status": c.status,
            "last_sync": c.last_sync.isoformat() if c.last_sync else None,
            "patient_count": c.patient_count
        } for c in connections
    ]

@app.get("/api/institution/collaborations", response_model=List[InstitutionCollaborationResponse])
async def get_institution_collaborations(
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Get all study collaborations for institution"""
    collaborators = db.query(StudyCollaborator).filter(
        StudyCollaborator.user_id == user.id
    ).all()

    result = []
    for collab in collaborators:
        study = collab.study
        result.append(InstitutionCollaborationResponse(
            id=collab.id,
            study_name=study.name if study else "Unknown Study",
            pi=study.principal_investigator if study else "Unknown",
            role=collab.role,
            status=collab.status,
            patient_contributed=study.patient_count or 0 if study else 0
        ))
    
    return result

@app.post("/api/institution/agreements")
async def create_institution_agreement(
    document_type: str,
    counterparty: Optional[str] = None,
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Create a new institution-level agreement (master DUA, BAA, etc.)"""
    if not user.institution_id:
        raise HTTPException(status_code=400, detail="Your account is not linked to an institution")

    submission = RegulatorySubmission(
        id=str(uuid.uuid4()),
        study_id=None,
        institution_id=user.institution_id,
        document_type=document_type,
        status="draft",
        notes=counterparty
    )
    db.add(submission)
    db.commit()
    
    return {"status": "success", "id": submission.id}

@app.post("/api/institution/irb-protocols")
async def create_irb_protocol(
    name: str,
    protocol_number: Optional[str] = None,
    user: User = Depends(require_institution_user),
    db: Session = Depends(get_db)
):
    """Create a new IRB protocol submission"""
    if not user.institution_id:
        raise HTTPException(status_code=400, detail="Your account is not linked to an institution")

    # Generate protocol number if not provided
    if not protocol_number:
        protocol_number = f"HEALTHDB-{datetime.now().year}-{str(uuid.uuid4())[:4].upper()}"
    
    submission = RegulatorySubmission(
        id=str(uuid.uuid4()),
        study_id=None,
        institution_id=user.institution_id,
        document_type="irb_protocol",
        protocol_number=protocol_number,
        status="draft",
        notes=name
    )
    db.add(submission)
    db.commit()
    
    return {"status": "success", "id": submission.id, "protocol_number": protocol_number}


# ============== Health Check ==============

class AdminResearcherDecision(BaseModel):
    # confirm-identity records that an operator established who this person
    # is, by whatever means they judged sufficient — a call to the department,
    # an institutional directory, a known colleague. It is deliberately not
    # an emailed magic link: proving control of a mailbox says nothing about
    # affiliation, and affiliation is the thing standing between an applicant
    # and other people's medical records.
    decision: Literal["approve", "revoke", "confirm-identity", "withdraw-identity"]


class AdminContactDecision(BaseModel):
    status: Literal["new", "contacted", "closed"]


@app.get("/api/admin/overview")
async def admin_overview(
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
    offset: int = Query(0, ge=0),
):
    """A bounded operator inbox; never return passwords or patient records."""
    contacts = db.query(ContactSubmission).order_by(ContactSubmission.created_at.desc(), ContactSubmission.id).offset(offset).limit(50).all()
    researchers = db.query(User).filter(User.user_type == "researcher").order_by(User.created_at.desc(), User.id).offset(offset).limit(50).all()
    return JSONResponse(headers={"Cache-Control": "no-store"}, content={
        "contacts": [{"id": c.id, "name": c.name, "email": c.email,
                      "organization": c.organization, "message": c.message,
                      "status": c.status, "interest": c.interest_type} for c in contacts],
        "researchers": [{"id": u.id, "name": u.name, "email": u.email,
                          "organization": u.organization, "verified": bool(u.is_verified),
                          "active": bool(u.is_active), "approved": u.researcher_approved_at is not None} for u in researchers],
        "has_more": len(contacts) == 50 or len(researchers) == 50,
        "capabilities": [
            {"name": "Self-service account registration", "enabled": SELF_SERVICE_REGISTRATION_ENABLED},
            {"name": "Synthetic FHIR uploads", "enabled": SYNTHETIC_FHIR_UPLOADS_ENABLED},
            {"name": "Data marketplace", "enabled": DATA_MARKETPLACE_ENABLED},
            {"name": "Patient study enrollment", "enabled": PATIENT_STUDY_ENROLLMENT_ENABLED},
            {"name": "Live EHR data ingestion", "enabled": False},
            {"name": "Commercial data licensing execution", "enabled": False},
        ],
    })


@app.post("/api/admin/researchers/{user_id}/decision")
async def admin_researcher_decision(
    user_id: str, body: AdminResearcherDecision,
    token_data: Dict = Depends(require_role("admin")), db: Session = Depends(get_db),
):
    """Record an operator's decision about one researcher account.

    Two separate gates, deliberately kept apart. Confirming identity says the
    operator established who this person is. Approving says they should have
    research access. One person doing both in one click would make the second
    decision invisible, so approval refuses to proceed until identity has been
    confirmed as its own act.
    """
    target = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not target or target.user_type != "researcher":
        raise HTTPException(404, "Researcher not found")

    if body.decision in ("confirm-identity", "withdraw-identity"):
        confirming = body.decision == "confirm-identity"
        if not confirming and target.researcher_approved_at:
            raise HTTPException(
                409, "Revoke research access before withdrawing identity confirmation.")
        target.is_verified = confirming
        db.add(DataAccessLog(
            user_id=token_data["sub"], access_type="researcher_" + body.decision,
            data_type="account", purpose="Researcher account " + target.id))
        db.commit()
        return {"identity_confirmed": target.is_verified,
                "approved": target.researcher_approved_at is not None}

    if body.decision == "approve" and not target.is_verified:
        raise HTTPException(
            409,
            "Confirm this researcher's identity and affiliation before "
            "approving access. That is a separate decision, recorded separately.",
        )
    if body.decision == "approve" and not target.is_active:
        raise HTTPException(409, "This account is inactive.")

    target.researcher_approved_at = datetime.utcnow() if body.decision == "approve" else None
    target.researcher_approved_by = token_data["sub"]
    db.add(DataAccessLog(user_id=token_data["sub"], access_type="researcher_" + body.decision,
                         data_type="account", purpose="Researcher account " + target.id))
    db.commit()
    return {"approved": target.researcher_approved_at is not None,
            "identity_confirmed": target.is_verified}


@app.post("/api/admin/contacts/{contact_id}/status")
async def admin_contact_status(
    contact_id: str, body: AdminContactDecision,
    token_data: Dict = Depends(require_role("admin")), db: Session = Depends(get_db),
):
    contact = db.query(ContactSubmission).filter(ContactSubmission.id == contact_id).with_for_update().first()
    if not contact:
        raise HTTPException(404, "Request not found")
    contact.status = body.status
    db.add(DataAccessLog(user_id=token_data["sub"], access_type="request_status",
                         data_type="contact", purpose=contact.id + ": " + body.status))
    db.commit()
    return {"status": contact.status}

class DateTruncationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    # Typed by a person who has read the preview. A stray or replayed POST
    # must not destroy anything.
    confirm: Literal["truncate-dates-permanently"]


def date_truncation_state(db: Session) -> dict:
    """How many stored clinical dates still carry a month and a day."""
    # Probe the table first. Without this, a database error would look like
    # "the column is already gone" and report nothing left to do.
    db.execute(text("SELECT COUNT(*) FROM extracted_medical_data")).scalar()
    try:
        remaining = db.execute(text(
            "SELECT COUNT(*) FROM extracted_medical_data "
            "WHERE original_date IS NOT NULL"
        )).scalar() or 0
        column_present = True
    except Exception:
        db.rollback()
        remaining, column_present = 0, False
    # Deliberately no "applied" key. This describes the database; whether a
    # request applied anything is a different question, and merging the two
    # into one dict let a no-op report success.
    return {
        "column_present": column_present,
        "rows_with_month_and_day": remaining,
        "already_applied": not column_present,
    }


@app.get("/api/admin/maintenance/date-truncation")
async def preview_date_truncation(
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """What the date migration would destroy. Reads only.

    Safe Harbor permits no date element more precise than a year. New records
    have stored a year only for some time; this reports what is left over from
    before that, so an operator sees the number before deciding.
    """
    state = date_truncation_state(db)
    return {
        **state,
        "reversible": False,
        "note": (
            "Backfills original_year, destroys the month and day, then drops "
            "the column. Restoring true dates would need a backup taken "
            "beforehand, and would reintroduce the Safe Harbor contradiction "
            "this removes."
        ) if state["column_present"] else "Already applied; the column is absent.",
    }


@app.post("/api/admin/maintenance/date-truncation")
async def run_date_truncation(
    request: DateTruncationRequest,
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Truncate stored clinical dates to the year. Irreversible.

    The same migration as `manage.py migrate-dates`, reachable by a named
    admin with a real session instead of requiring a database URL. Authority
    comes from a person's role, not from a shared secret, so the action is
    attributable.
    """
    before = date_truncation_state(db)
    if not before["column_present"]:
        return {**before, "applied": False, "reason": "Already applied."}

    audit_logger.warning(
        f"AUDIT: date_truncation starting by={token_data['sub']} "
        f"rows={before['rows_with_month_and_day']}"
    )
    migrate_truncate_original_dates(engine)
    # Re-read rather than trusting the migration's account of itself.
    after = date_truncation_state(db)
    audit_logger.warning(f"AUDIT: date_truncation finished result={after}")
    return {
        "applied": True,
        "rows_truncated": before["rows_with_month_and_day"],
        "rows_remaining": after["rows_with_month_and_day"],
        "column_present": after["column_present"],
    }


class ReleaseReviewDecision(BaseModel):
    decision: Literal["approve", "decline"]
    note: str = ""


@app.get("/api/admin/release-reviews")
async def list_release_reviews(
    include_decided: bool = Query(False),
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Extracts held because releasing them would allow a differencing attack.

    Carries counts, ids and the shape of the collision. Never the subjects:
    a reviewer decides whether a group of people can be singled out, and
    naming them here would be the disclosure the hold exists to prevent.
    """
    query = db.query(ReleaseReview)
    if not include_decided:
        query = query.filter(ReleaseReview.status == "pending")
    reviews = query.order_by(ReleaseReview.created_at.desc()).limit(100).all()

    out = []
    for review in reviews:
        requester = db.query(User).filter(User.id == review.requested_by_user_id).first()
        study = db.query(Study).filter(Study.id == review.study_id).first()
        out.append({
            "id": str(review.id),
            "job_id": str(review.job_id),
            "study_id": str(review.study_id),
            "study_name": study.name if study else None,
            # Every approved researcher here was confirmed by a named person,
            # so a decision can be made about someone rather than about a row.
            "requested_by": requester.email if requester else None,
            "requested_by_organization": requester.organization if requester else None,
            "shape": review.collision_shape,
            "subjects_differing": review.subjects_differing,
            "threshold": review.threshold,
            "detail": review.detail,
            "status": review.status,
            "created_at": review.created_at.isoformat() if review.created_at else None,
            "decided_at": review.decided_at.isoformat() if review.decided_at else None,
            "decision_note": review.decision_note,
        })
    return out


@app.post("/api/admin/release-reviews/{review_id}")
async def decide_release_review(
    review_id: str,
    body: ReleaseReviewDecision,
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Release a held extract, or refuse it. Attributable to a named admin.

    Approving re-runs the extraction rather than releasing a file prepared
    earlier. Nothing was built when the hold was placed, and consent can have
    been revoked in the meantime — the approval clears this one collision, it
    does not bypass the gates.
    """
    review = db.query(ReleaseReview).filter(ReleaseReview.id == review_id).first()
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    if review.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"This review was already {review.status}.",
        )

    job = db.query(ExtractionJob).filter(ExtractionJob.id == review.job_id).first()
    study = db.query(Study).filter(Study.id == review.study_id).first()
    if not job or not study:
        raise HTTPException(status_code=404, detail="Held extract no longer exists")

    review.decided_by_user_id = token_data["sub"]
    review.decided_at = datetime.utcnow()
    review.decision_note = (body.note or "").strip()

    if body.decision == "decline":
        review.status = "declined"
        job.status = "failed"
        job.error_message = (
            "This extract was not released. Releasing it alongside an earlier "
            "extract would have identified individual people by comparing the "
            "two. Broaden the cohort, or ask about a narrower extract directly."
            + (f" Reviewer's note: {review.decision_note}" if review.decision_note else "")
        )
        audit_logger.warning(
            f"AUDIT: release_review_declined review={review.id} job={job.id} "
            f"by={token_data['sub']}"
        )
        db.commit()
        return {"status": "declined", "job_status": job.status}

    review.status = "approved"
    audit_logger.warning(
        f"AUDIT: release_review_approved review={review.id} job={job.id} "
        f"by={token_data['sub']} differing={review.subjects_differing}"
    )
    db.commit()

    # Re-run through the same path, which re-checks consent, approvals and
    # disclosure risk from scratch. The approval is consumed only if the
    # subjects are still the ones that were reviewed.
    process_extraction_job(db, job, study, review.requested_by_user_id)
    db.refresh(job)
    return {"status": "approved", "job_status": job.status,
            "error_message": job.error_message}


@app.get("/api/admin/maintenance/missing-years")
async def preview_year_repair(
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """How many stored records lost their clinical year, and how many can get it back.

    Reads only. See api/year_repair.py for how this happened and why the
    repair is a copy rather than a guess.
    """
    from .year_repair import survey

    state = survey(db.query(ExtractedMedicalData).all())
    return {
        **state,
        "reversible": True,
        "note": (
            "Copies the year each record already carries in its payload into "
            "the queryable column. Rows that state no year are left alone; "
            "rows that already have one are never overwritten."
        ) if state["rows_repairable"] else
        "Nothing to repair: every record that states a year has it stored.",
    }


@app.post("/api/admin/maintenance/missing-years")
async def run_year_repair(
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Restore the clinical year to records stored without one.

    Only fills gaps, never overwrites, and writes nothing it cannot read out
    of the same row. Attributable to a named admin, like the other
    maintenance actions.
    """
    from .year_repair import repairable, survey

    rows = db.query(ExtractedMedicalData).all()
    before = survey(rows)
    if not before["rows_repairable"]:
        return {**before, "applied": False, "rows_repaired": 0,
                "reason": "Nothing to repair."}

    audit_logger.warning(
        f"AUDIT: year_repair starting by={token_data['sub']} "
        f"rows={before['rows_repairable']}"
    )
    repaired = 0
    for row in rows:
        year = repairable(row)
        if year is not None:
            row.original_year = year
            repaired += 1
    db.commit()

    # Re-read rather than trusting the loop's account of itself.
    after = survey(db.query(ExtractedMedicalData).all())
    audit_logger.warning(f"AUDIT: year_repair finished result={after}")
    return {"applied": True, "rows_repaired": repaired, **after}


@app.get("/api/admin/maintenance/unverified-claims")
async def preview_verification_claims(
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """How many stored records claim a verification nothing performed. Reads only."""
    total = db.query(ExtractedMedicalData).count()
    claimed = db.query(ExtractedMedicalData).filter(
        or_(ExtractedMedicalData.is_verified.is_(True),
            ExtractedMedicalData.verification_date.isnot(None))
    ).count()
    return {
        "records_total": total,
        "records_claiming_verification": claimed,
        "reversible": True,
        "note": (
            "Clears the verification flag and timestamp, and replaces the "
            "stored quality score with measured completeness. Removes a claim; "
            "adds none."
        ) if claimed else "Nothing claims a verification that did not happen.",
    }


@app.post("/api/admin/maintenance/unverified-claims")
async def run_verification_claim_repair(
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Withdraw verification claims nothing performed, and measure the score.

    The read paths already compute completeness rather than trusting the
    column, so this is not what keeps the number honest — it is what stops a
    false attestation sitting in the database waiting for a query that was
    never written yet.
    """
    rows = db.query(ExtractedMedicalData).filter(
        or_(ExtractedMedicalData.is_verified.is_(True),
            ExtractedMedicalData.verification_date.isnot(None))
    ).all()
    if not rows:
        return {"applied": False, "records_corrected": 0,
                "reason": "Nothing claims a verification that did not happen."}

    audit_logger.warning(
        f"AUDIT: verification_claim_repair starting by={token_data['sub']} "
        f"rows={len(rows)}"
    )
    for row in rows:
        row.is_verified = False
        row.verification_date = None
        row.data_quality_score = quality_score(
            row.deidentified_data or {}, row.data_category, row.data_type)
    db.commit()

    # Re-read rather than trusting the loop's account of itself.
    remaining = db.query(ExtractedMedicalData).filter(
        or_(ExtractedMedicalData.is_verified.is_(True),
            ExtractedMedicalData.verification_date.isnot(None))
    ).count()
    audit_logger.warning(
        f"AUDIT: verification_claim_repair finished remaining={remaining}")
    return {"applied": True, "records_corrected": len(rows),
            "records_claiming_verification": remaining}


@app.get("/api/health/invariants")
async def health_invariants(
    token_data: Dict = Depends(require_role("admin")),
    db: Session = Depends(get_db)
):
    """Re-derive every safety property from live data.

    Admin-gated and deliberately not part of /api/health: this runs a dozen
    queries, and a health check that can itself exhaust the database is a
    liability rather than a safeguard.
    """
    from .self_audit import run_audit

    report = run_audit(db)
    return JSONResponse(
        status_code=200 if report.ok else 503,
        headers={"Cache-Control": "no-store"},
        content={"summary": report.summary(), **report.as_dict()},
    )


@app.get("/api/health")
async def health_check(db: Session = Depends(get_db)):
    """Health check endpoint"""
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        audit_logger.exception("Health check database probe failed")
        # A misconfiguration is a different fact from an unreachable database,
        # and the operator reading this is trying to tell them apart. Carries
        # no credentials: it reports that DATABASE_URL is unset, never a URL.
        from .database import DATABASE_CONFIG_ERROR
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"}, content={
            "status": "degraded", "timestamp": checked_at,
            "version": "1.0.0", "database": "unavailable",
            "reason": DATABASE_CONFIG_ERROR or
                      "The database did not answer. Check that it is running "
                      "and reachable from this deployment.",
            "revision": os.environ.get("VERCEL_GIT_COMMIT_SHA", "unknown"),
        })
    return JSONResponse(headers={"Cache-Control": "no-store"}, content={
        "status": "healthy", "timestamp": checked_at,
        "version": "1.0.0", "database": "connected",
        "revision": os.environ.get("VERCEL_GIT_COMMIT_SHA", "unknown"),
    })


from .research_readiness import readiness_report


def require_readiness_user(user: User = Depends(current_user)) -> User:
    if user.user_type == 'admin':
        return user
    return require_approved_researcher(user)


class ResearchEvidenceRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    category: Literal['ehr_validation', 'deidentification', 'institution_agreement', 'research_authority', 'data_license', 'security_review', 'consent_authorization', 'withdrawal_procedure']
    reference: str = Field(min_length=3, max_length=120, pattern=r'^[A-Za-z0-9_.:/-]+$')
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    scope: str = Field(min_length=10, max_length=200)
    expires_at: datetime


@app.get('/api/researcher/studies/{study_id}/readiness')
def get_research_readiness(study_id: str, response: Response, user: User = Depends(require_readiness_user), db: Session = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    if user.user_type != 'admin':
        require_study_access(db, study_id, user.id)
    elif not db.query(Study).filter(Study.id == study_id).first():
        raise HTTPException(404, 'Study not found')
    rows = db.query(ResearchEvidence).filter(ResearchEvidence.study_id == study_id).order_by(ResearchEvidence.created_at.desc()).all()
    report = readiness_report(rows)
    study = db.query(Study).filter(Study.id == study_id).first()
    submitters = {row.id: row.submitted_by for row in rows}
    for item in report['evidence']:
        item['can_independently_review'] = user.user_type == 'admin' and submitters[item['id']] != user.id
        history = item['review_history']
        item['can_close_withdrawal'] = item['can_independently_review'] and item['status'] == 'withdrawn' and bool(history) and history[-1].get('reviewer_id') != user.id
    return {**report, 'can_review': user.user_type == 'admin', 'can_submit': study.user_id == user.id}


@app.post('/api/researcher/studies/{study_id}/readiness')
def submit_research_evidence(study_id: str, request: ResearchEvidenceRequest, user: User = Depends(require_readiness_user), db: Session = Depends(get_db)):
    study = require_study_access(db, study_id, user.id)
    if study.user_id != user.id:
        raise HTTPException(403, 'Only the study owner can submit evidence')
    if request.expires_at.tzinfo is None:
        raise HTTPException(422, 'Expiration must include a timezone')
    expires = request.expires_at.astimezone(timezone.utc).replace(tzinfo=None)
    if expires <= datetime.utcnow():
        raise HTTPException(422, 'Evidence expiration must be in the future')
    row = ResearchEvidence(study_id=study_id, category=request.category, reference=request.reference,
                          sha256=request.sha256, scope=request.scope, expires_at=expires,
                          submitted_by=user.id)
    db.add(row)
    db.commit()
    return {'id': row.id, 'status': row.status}


class EvidenceReviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decision: Literal['verified', 'rejected', 'revoked']


@app.post('/api/research-evidence/{evidence_id}/review')
def review_research_evidence(evidence_id: str, request: EvidenceReviewRequest, token_data: Dict = Depends(require_role('admin')), db: Session = Depends(get_db)):
    row = db.query(ResearchEvidence).filter(ResearchEvidence.id == evidence_id).first()
    if not row:
        raise HTTPException(404, 'Evidence not found')
    if row.submitted_by == token_data['sub']:
        raise HTTPException(403, 'Independent review is required')
    expected = 'verified' if request.decision == 'revoked' else 'submitted'
    if row.status != expected:
        raise HTTPException(409, 'Invalid review transition; submit a new evidence version')
    if request.decision == 'verified' and row.expires_at <= datetime.utcnow():
        raise HTTPException(409, 'Expired evidence cannot be verified')
    reviewed_at = datetime.utcnow()
    history = list(row.review_history or []) + [{'decision': request.decision, 'reviewer_id': token_data['sub'], 'at': reviewed_at.isoformat() + 'Z'}]
    changed = db.query(ResearchEvidence).filter(ResearchEvidence.id == evidence_id, ResearchEvidence.status == expected).update({
        'status': request.decision, 'reviewed_by': token_data['sub'],
        'reviewed_at': reviewed_at, 'review_history': history,
    }, synchronize_session=False)
    if not changed:
        db.rollback()
        raise HTTPException(409, 'Evidence changed during review; reload before retrying')
    db.commit()
    return {'id': evidence_id, 'status': request.decision, 'live_data_enabled': False}


# Run with: uvicorn api.main:app --reload
from .research_workspace import register_workspace
register_workspace(app, get_db, require_readiness_user, require_study_access)
from .site_feasibility import register_site_feasibility
register_site_feasibility(app, get_db, require_readiness_user, require_study_access)
from .work_ledger import register_work_ledger
register_work_ledger(app, get_db, require_readiness_user, require_study_access)
from .evidence_withdrawal import register_evidence_withdrawal
register_evidence_withdrawal(app, get_db, require_readiness_user)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
