from fastapi import APIRouter, Depends
from app.auth import get_current_user, get_supabase_client
from app.models.schemas import BuildingResponse

router = APIRouter(prefix="/api/buildings", tags=["buildings"])

# The building every account has until it names others (migration 026 gives the same row to
# every account that already owns data).
DEFAULT_BUILDING = {"id": "default", "name": "Default", "is_default": True}


def _read_buildings(supabase, user_id: str) -> list[dict]:
    """This user's buildings, the default one first, then by name."""
    result = (
        supabase.table("buildings")
        .select("id, name, is_default")
        .eq("user_id", user_id)
        .order("is_default", desc=True)
        .order("name")
        .execute()
    )
    return result.data or []


def ensure_buildings(supabase, user_id: str) -> list[dict]:
    """This user's buildings. A user with none gets ('default', 'Default') first: the backend's
    client uses the service role, which bypasses the table's row-level security. The insert
    ignores a duplicate, so two first requests at once cannot fail each other."""
    rows = _read_buildings(supabase, user_id)
    if rows:
        return rows
    supabase.table("buildings").upsert(
        {"user_id": user_id, **DEFAULT_BUILDING},
        on_conflict="user_id,id",
        ignore_duplicates=True,
    ).execute()
    return _read_buildings(supabase, user_id)


@router.get("", response_model=list[BuildingResponse])
async def list_buildings(user_id: str = Depends(get_current_user)):
    return ensure_buildings(get_supabase_client(), user_id)
