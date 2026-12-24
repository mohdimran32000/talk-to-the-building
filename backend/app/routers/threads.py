from fastapi import APIRouter, Depends, HTTPException
from app.auth import get_current_user, get_supabase_client
from app.models.schemas import ThreadCreate, ThreadPatch, ThreadResponse
from app.routers.buildings import ensure_buildings

router = APIRouter(prefix="/api/threads", tags=["threads"])

BUILDINGS_LOCKED = "buildings are locked once the chat has a message - open a new chat"


def validate_buildings(requested: list[str], owned: list[str]) -> list[str]:
    """The requested building ids without repeats, in the order first given.
    Raises ValueError for an id the user does not own."""
    chosen: list[str] = []
    for building in requested:
        if building not in owned:
            raise ValueError(f"unknown building: {building!r}")
        if building not in chosen:
            chosen.append(building)
    return chosen


def buildings_locked(message_count: int) -> bool:
    """A chat's building set is fixed by its first message."""
    return message_count > 0


def _checked_buildings(supabase, user_id: str, requested: list[str]) -> list[str]:
    """The requested set checked against the user's own buildings; 422 on an unknown id."""
    if not requested:
        return []
    owned = [b["id"] for b in ensure_buildings(supabase, user_id)]
    try:
        return validate_buildings(requested, owned)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("", response_model=ThreadResponse)
async def create_thread(
    body: ThreadCreate,
    user_id: str = Depends(get_current_user),
):
    supabase = get_supabase_client()
    data = {"user_id": user_id}
    if body.title:
        data["title"] = body.title
    if body.buildings:
        data["buildings"] = _checked_buildings(supabase, user_id, body.buildings)

    result = supabase.table("threads").insert(data).execute()
    return result.data[0]


@router.get("", response_model=list[ThreadResponse])
async def list_threads(user_id: str = Depends(get_current_user)):
    supabase = get_supabase_client()
    result = (
        supabase.table("threads")
        .select("*")
        .eq("user_id", user_id)
        .order("updated_at", desc=True)
        .execute()
    )
    return result.data


@router.get("/{thread_id}", response_model=ThreadResponse)
async def get_thread(thread_id: str, user_id: str = Depends(get_current_user)):
    supabase = get_supabase_client()
    result = (
        supabase.table("threads")
        .select("*")
        .eq("id", thread_id)
        .eq("user_id", user_id)
        .maybe_single()
        .execute()
    )
    # maybe_single() returns None (not a response object) when no rows match
    # on this supabase-py version, so guard before touching .data
    if result is None or not result.data:
        raise HTTPException(status_code=404, detail="Thread not found")
    return result.data


@router.patch("/{thread_id}", response_model=ThreadResponse)
async def patch_thread(
    thread_id: str,
    body: ThreadPatch,
    user_id: str = Depends(get_current_user),
):
    supabase = get_supabase_client()
    thread = (
        supabase.table("threads")
        .select("id")
        .eq("id", thread_id)
        .eq("user_id", user_id)
        .maybe_single()
        .execute()
    )
    if thread is None or not thread.data:
        raise HTTPException(status_code=404, detail="Thread not found")

    sent = (
        supabase.table("messages")
        .select("id")
        .eq("thread_id", thread_id)
        .limit(1)
        .execute()
    )
    if buildings_locked(len(sent.data or [])):
        raise HTTPException(status_code=409, detail=BUILDINGS_LOCKED)

    chosen = _checked_buildings(supabase, user_id, body.buildings)
    result = (
        supabase.table("threads")
        .update({"buildings": chosen})
        .eq("id", thread_id)
        .eq("user_id", user_id)
        .execute()
    )
    return result.data[0]


@router.delete("/{thread_id}")
async def delete_thread(thread_id: str, user_id: str = Depends(get_current_user)):
    supabase = get_supabase_client()
    result = (
        supabase.table("threads")
        .delete()
        .eq("id", thread_id)
        .eq("user_id", user_id)
        .execute()
    )
    return {"ok": True}
