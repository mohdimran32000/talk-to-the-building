import io
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, BackgroundTasks, Query
from app.auth import get_current_user, get_supabase_client, get_user_profile
from app.models.schemas import DocumentResponse, FilePatch
from app.routers.buildings import DEFAULT_BUILDING, ensure_buildings
from app.routers.threads import _checked_buildings
from app.services.folder_service import normalize_path
from app.services.ingestion import _sanitize_table_name, ingest_document, ingest_document_update
from app.services.record_manager import compute_file_hash, determine_action

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/files", tags=["files"])

_ingestion_semaphore = threading.Semaphore(2)


def _throttled_ingest(func, *args, **kwargs):
    acquired = _ingestion_semaphore.acquire(timeout=300)
    try:
        if not acquired:
            logger.error("Ingestion queue full — skipping")
            return
        func(*args, **kwargs)
    except Exception as e:
        logger.error(f"Ingestion crashed: {e}", exc_info=True)
    finally:
        if acquired:
            _ingestion_semaphore.release()


def _refuse_other_building(existing: dict, building: Optional[str]) -> None:
    """A document is identified by (scope, owner, folder, name); the building is a label on it.
    An upload that names a building and meets a stored document of the same identity under a
    different one must not be skipped or overwritten as if it had gone where the caller asked:
    answer 409. No building named = no opinion, so the stored document keeps its own."""
    held = existing.get("building")
    if building is not None and held is not None and held != building:
        raise HTTPException(
            status_code=409,
            detail=(f"a file with this name already exists in this folder under building {held!r} - "
                    "upload it to another folder, or delete the existing file first"),
        )


def _table_names(file_name: str, contents: bytes) -> list[str]:
    """The SQL table names the ingestion will give this file: one for a CSV, one per sheet for an Excel
    workbook, none for anything else. A workbook that cannot be opened has none here - the ingestion
    reports that failure on the document."""
    ext = os.path.splitext(file_name)[1].lower()
    if ext == ".csv":
        return [_sanitize_table_name(file_name)]
    if ext not in (".xlsx", ".xlsm"):
        return []
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(contents), read_only=True)
        try:
            return [_sanitize_table_name(file_name, title) for title in wb.sheetnames]
        finally:
            wb.close()
    except Exception as e:  # noqa: BLE001 - a broken upload must not turn into a server error here
        logger.warning("could not list the sheets of %r (%s: %s)", file_name, type(e).__name__, e)
        return []


def _refuse_table_name_in_other_building(supabase, user_id: str, file_name: str, contents: bytes,
                                         building: Optional[str]) -> None:
    """A CSV or an Excel sheet becomes one SQL table named after it. Agent mode loads every ticked
    building's tables into one database, so two buildings holding the same table name would break its
    CREATE TABLE whenever both are ticked: a file with a table name this user already holds under
    another building is refused with 409. No building named = the account's default building."""
    holders = {}
    for name in _table_names(file_name, contents):
        rows = (supabase.table("structured_data").select("building")
                .eq("user_id", user_id).eq("table_name", name).execute().data) or []
        found = {r.get("building") for r in rows if r.get("building") is not None}
        if found:
            holders[name] = found
    if not holders:
        return
    if building is None:
        owned = ensure_buildings(supabase, user_id)
        building = next((b["id"] for b in owned if b.get("is_default")), DEFAULT_BUILDING["id"])
    for table, held in holders.items():
        others = sorted(held - {building})
        if not others:
            continue
        raise HTTPException(
            status_code=409,
            detail=(f"a table named {table!r} already exists under building {others[0]!r} - two buildings "
                    "cannot hold tables of the same name; rename the file or delete the existing table first"),
        )


def _upload_to_storage(supabase, user_id: str, document_id: str, file_name: str,
                       contents: bytes, mime_type: str) -> None:
    """Persist the original blob to Supabase Storage so future re-indexing
    (Phase 2 backfill_content_markdown.py + any future re-Docling pass) can
    recover it. Path: documents/{user_id}/{document_id}{ext}.

    Failure is NON-FATAL — the ingest path still runs and the document still
    reaches status='ready' even if Storage is unavailable. Plan 03's backfill
    marks rows whose blobs are missing as 'requires_user_reupload' (per CONTEXT.md
    §LOCKED—Backfill scope reframe).
    """
    ext = os.path.splitext(file_name)[1]   # includes leading dot, e.g. '.pdf' or ''
    storage_path = f"{user_id}/{document_id}{ext}"
    try:
        supabase.storage.from_("documents").upload(
            storage_path,
            contents,
            file_options={"content-type": mime_type, "upsert": "true"},
        )
        logger.info(
            f"Storage upload OK: doc={document_id} path={storage_path} bytes={len(contents)}"
        )
    except Exception as e:
        logger.warning(
            f"Storage upload failed (non-fatal) for {document_id} path={storage_path}: {e}"
        )


@router.post("/upload", response_model=DocumentResponse)
async def upload_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    folder_path: str = Query("/", description="Canonical folder path"),
    scope: str = Query("user", pattern="^(user|global)$",
                       description="'user' (default) or 'global'; admin required for 'global'"),
    building: Optional[str] = Query(
        None,
        description="Id of one of the caller's buildings. Omitted = the caller's default building "
                    "(the database fills it in); required for scope='global'",
    ),
    user_id: str = Depends(get_current_user),
):
    supabase = get_supabase_client()
    contents = await file.read()
    file_name = file.filename or "unnamed"
    mime_type = file.content_type or "application/octet-stream"

    # Pitfall 4 belt: normalize the path at the router boundary.
    try:
        folder_path = normalize_path(folder_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Admin gate for global scope (inline mirror of auth.py:46-51).
    if scope == "global":
        profile = get_user_profile(user_id)
        if not profile or not profile.get("is_admin"):
            raise HTTPException(status_code=403, detail="Admin required for global scope")
        # A global document has no owning user, so the database has no default building to
        # give it (migration 026 raises): say so here instead of failing in the insert.
        if building is None:
            raise HTTPException(status_code=422, detail="a global upload needs a building")
        # Migration 012 coupling CHECK: scope='global' requires user_id IS NULL.
        effective_user_id = None
        # Pitfall F: avoid 'None' in storage path; use 'global' segment so the
        # path is well-formed. Migration 018 RLS rejects this for the authenticated
        # role; service-role bypasses (admin / backend reads work).
        storage_user_segment = "global"
    else:
        effective_user_id = user_id
        storage_user_segment = user_id

    # A building label must be one of the caller's own (the same check a chat's tick-boxes get);
    # 422 on an unknown id. For scope='global' the caller is the admin.
    if building is not None:
        building = _checked_buildings(supabase, user_id, [building])[0]
    _refuse_table_name_in_other_building(supabase, user_id, file_name, contents, building)

    # Record Manager: check for duplicates (Plan 03 extended dedup key).
    file_hash = compute_file_hash(contents)
    record_action = determine_action(
        file_hash, file_name, user_id, supabase,
        scope=scope, folder_path=folder_path,
    )

    if record_action.action == "skip":
        doc = supabase.table("documents").select("*") \
            .eq("id", record_action.document_id).single().execute().data
        _refuse_other_building(doc, building)
        doc["action"] = "skipped"
        return doc

    if record_action.action == "update":
        if building is not None:
            held = supabase.table("documents").select("building") \
                .eq("id", record_action.document_id).single().execute().data
            _refuse_other_building(held or {}, building)
        # HI-04: previously sent "now()" as a JSON string literal — PostgREST passes
        # this through as text and Postgres does not recognize the 'now()' literal
        # for timestamptz cast (only the special string 'now' without parens). Use
        # an ISO-formatted UTC timestamp so the field is set correctly regardless
        # of whether a column-level trigger exists.
        supabase.table("documents").update({
            "file_size": len(contents),
            "mime_type": mime_type,
            "status": "pending",
            "error_message": None,
            # FOLDER-05: persist content_hash synchronously so an immediate re-upload
            # of the same bytes is correctly classified as 'skip' by determine_action,
            # without waiting for the background ingestion task to complete.
            "content_hash": file_hash,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", record_action.document_id).execute()

        doc = supabase.table("documents").select("*") \
            .eq("id", record_action.document_id).single().execute().data

        _upload_to_storage(
            supabase,
            user_id=storage_user_segment,
            document_id=doc["id"],
            file_name=file_name,
            contents=contents,
            mime_type=mime_type,
        )

        background_tasks.add_task(
            _throttled_ingest,
            ingest_document_update,
            document_id=doc["id"],
            file_content=contents,
            mime_type=mime_type,
            file_name=file_name,
            user_id=user_id,
            supabase_client=supabase,
        )
        doc["action"] = "updated"
        return doc

    # action == "create": new document
    new_row = {
        "user_id": effective_user_id,
        "scope": scope,                  # NEW (Phase 3 / FOLDER-07)
        "folder_path": folder_path,      # NEW (Phase 3 / FOLDER-07)
        "file_name": file_name,
        "file_size": len(contents),
        "mime_type": mime_type,
        "status": "pending",
        # FOLDER-05: persist content_hash synchronously so an immediate re-upload
        # of the same bytes is correctly classified as 'skip' by determine_action,
        # without waiting for the background ingestion task to complete.
        "content_hash": file_hash,
    }
    if building is not None:
        # Left out, the BEFORE INSERT trigger of migration 026 gives the owner's default building.
        new_row["building"] = building
    doc = supabase.table("documents").insert(new_row).execute().data[0]

    _upload_to_storage(
        supabase,
        user_id=storage_user_segment,
        document_id=doc["id"],
        file_name=file_name,
        contents=contents,
        mime_type=mime_type,
    )

    background_tasks.add_task(
        _throttled_ingest,
        ingest_document,
        document_id=doc["id"],
        file_content=contents,
        mime_type=mime_type,
        file_name=file_name,
        user_id=user_id,
        supabase_client=supabase,
    )
    doc["action"] = "created"
    return doc


@router.get("", response_model=list[DocumentResponse])
async def list_files(user_id: str = Depends(get_current_user)):
    supabase = get_supabase_client()
    return supabase.table("documents").select("*").eq("user_id", user_id).order("created_at", desc=True).execute().data


@router.delete("/{file_id}")
async def delete_file(file_id: str, user_id: str = Depends(get_current_user)):
    supabase = get_supabase_client()
    try:
        record = supabase.table("documents").select("id").eq("id", file_id).eq("user_id", user_id).maybe_single().execute()
        if not record or not record.data:
            raise HTTPException(status_code=404, detail="Document not found")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=404, detail="Document not found")
    supabase.table("documents").delete().eq("id", file_id).execute()
    return {"status": "deleted"}


@router.patch("/{file_id}", response_model=DocumentResponse)
async def patch_file(
    file_id: str,
    body: FilePatch,
    user_id: str = Depends(get_current_user),
):
    sb = get_supabase_client()

    # Lookup for admin-gate decision; 404 cleanly if missing.
    try:
        doc_resp = sb.table("documents").select("*").eq("id", file_id).maybe_single().execute()
    except Exception:
        raise HTTPException(status_code=404, detail="Document not found")
    if not doc_resp or not doc_resp.data:
        raise HTTPException(status_code=404, detail="Document not found")
    existing = doc_resp.data

    # CR-03: Ownership guard for user-scope rows. The supabase client used here is
    # service-role (bypasses RLS), so the application layer MUST enforce ownership
    # explicitly — mirrors the pattern already in delete_file (line 187). Returning
    # 404 (not 403) avoids leaking whether the UUID exists for another user.
    if existing["scope"] == "user" and existing.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Document not found")

    # Admin gate AFTER lookup — gate decision depends on existing.scope.
    if existing["scope"] == "global":
        profile = get_user_profile(user_id)
        if not profile or not profile.get("is_admin"):
            raise HTTPException(status_code=403, detail="Admin required for global document")

    # CRITICAL: scope is IMMUTABLE — Migration 015's forbid_scope_mutation trigger
    # is the bedrock. FilePatch model deliberately omits scope (Pydantic v2 ignores
    # unknown fields on body parsing); explicit safety net via update_data dict
    # building (only file_name and folder_path get passed through).
    update_data: dict = {}
    if body.file_name is not None:
        # MD-01: basic file_name hygiene. The dedup unique index already rejects
        # collisions (with a leaky 23505 — proper 409 mapping is deferred to
        # Phase 6 per RESEARCH §Open Questions Q2), but `/`, `\`, NUL, and
        # absurd lengths break downstream consumers (storage path computation
        # via os.path.splitext, UI rendering). Reject early at the boundary.
        fn = body.file_name
        if (
            "/" in fn
            or "\\" in fn
            or "\x00" in fn
            or len(fn) > 255
            or len(fn) == 0
        ):
            raise HTTPException(status_code=400, detail="invalid file_name")
        update_data["file_name"] = fn
    if body.folder_path is not None:
        try:
            update_data["folder_path"] = normalize_path(body.folder_path)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")

    # CR-03 defense in depth: scope the UPDATE so a TOCTOU between lookup and
    # mutation cannot let a user write to another user's row even if a future
    # bug weakens the ownership guard above. For scope='user' rows, also filter
    # by user_id; for scope='global' the admin gate is sufficient (user_id IS NULL).
    update_q = sb.table("documents").update(update_data).eq("id", file_id)
    if existing["scope"] == "user":
        update_q = update_q.eq("user_id", user_id)
    update_q.execute()
    return sb.table("documents").select("*").eq("id", file_id).single().execute().data
