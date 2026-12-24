"""test_files_building.py - an upload through the app carries a building label.

POST /api/files/upload takes an optional `building` query parameter:
  * it is checked against the buildings the uploader owns (the same check a chat's tick-boxes get);
  * it is written to the new `documents` row;
  * omitted on a user-scope upload = the account's default building, which the database's
    BEFORE INSERT trigger fills in (migration 026);
  * a global-scope upload (no owning user) has no default to fall back on, so the trigger raises -
    the router must demand a building first and answer 422 itself;
  * a file already stored at the same folder and name under another building is refused with 409
    instead of being silently skipped or overwritten into the wrong building.

Runs offline: the database is an in-memory fake Supabase client that also plays the migration's
trigger and foreign key, the background ingestion never runs. Invented ids only - this repository
is public.

Run:
    venv/Scripts/python -X utf8 tests/test_files_building.py
"""
import asyncio
import inspect
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# app.services.ingestion builds its genai.Client from this at import time; no call is ever made.
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routers import files

FAILS = []


def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {'' if cond else detail}")
    if not cond:
        FAILS.append(name)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# A fake Supabase client: in-memory tables, the query-builder steps the upload route and
# record_manager.determine_action use, plus what migration 026 does on an insert.
# ---------------------------------------------------------------------------
class FakeQuery:
    def __init__(self, sb, name):
        self.sb, self.name = sb, name
        self.op, self.payload = "select", None
        self.cols, self.filters, self.orders, self.one = "*", [], [], False

    def select(self, cols="*", **kw):
        self.cols = cols
        return self

    def eq(self, col, value):
        self.filters.append((col, value))
        return self

    def is_(self, col, value):  # .is_("user_id", "null") = IS NULL
        self.filters.append((col, None if value == "null" else value))
        return self

    def order(self, col, desc=False):
        self.orders.append((col, desc))
        return self

    def maybe_single(self):
        self.one = True
        return self

    def single(self):
        self.one = True
        return self

    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def upsert(self, row, *, on_conflict="", ignore_duplicates=False, **kw):
        self.op, self.payload = "upsert", row
        self.keys = [k.strip() for k in on_conflict.split(",") if k.strip()]
        return self

    def update(self, patch):
        self.op, self.payload = "update", patch
        return self

    def execute(self):
        sb, rows = self.sb, self.sb.data.setdefault(self.name, [])
        sb.log.append((self.name, self.op, self.payload, list(self.filters)))
        if self.op == "upsert":  # always ignore_duplicates here
            row = dict(self.payload)
            if not any(all(r.get(k) == row.get(k) for k in self.keys) for r in rows):
                rows.append(row)
            return SimpleNamespace(data=[dict(row)])
        if self.op == "insert":
            row = dict(self.payload)
            sb.fill(self.name, row)
            rows.append(row)
            return SimpleNamespace(data=[dict(row)])
        hit = [r for r in rows if all(r.get(c) == v for c, v in self.filters)]
        if self.op == "update":
            for r in hit:
                r.update(self.payload)
            return SimpleNamespace(data=[dict(r) for r in hit])
        hit = [dict(r) for r in hit]
        for col, desc in reversed(self.orders):  # the first order() is the main key
            hit.sort(key=lambda r, c=col: (r.get(c) is None, r.get(c)), reverse=desc)
        if self.cols.strip() != "*":
            want = [c.strip() for c in self.cols.split(",")]
            hit = [{k: r.get(k) for k in want} for r in hit]
        if self.one:
            return SimpleNamespace(data=hit[0] if hit else None)
        return SimpleNamespace(data=hit)


class FakeBucket:
    def __init__(self, sb):
        self.sb = sb

    def upload(self, path, contents, file_options=None):
        self.sb.stored.append(path)


class FakeStorage:
    def __init__(self, sb):
        self.sb = sb

    def from_(self, bucket):
        return FakeBucket(self.sb)


class FakeSB:
    def __init__(self, data=None):
        self.data = {k: [dict(r) for r in v] for k, v in (data or {}).items()}
        self.log, self.stored, self.serial = [], [], 0
        self.storage = FakeStorage(self)

    def table(self, name):
        return FakeQuery(self, name)

    def fill(self, table, row):
        """What the database does to an inserted row."""
        self.serial += 1
        if table != "documents":
            return
        row.setdefault("id", f"d{self.serial}")
        row.setdefault("created_at", "2026-12-21T09:00:00+00:00")
        row.setdefault("updated_at", "2026-12-21T09:00:00+00:00")
        row.setdefault("error_message", None)
        if row.get("building") is None:  # documents_fill_building()
            if row.get("scope") == "global":
                raise RuntimeError("global document needs a building")
            owned = [b for b in self.data.get("buildings", []) if b["user_id"] == row["user_id"]]
            default = next((b["id"] for b in owned if b["is_default"]), "default")
            row["building"] = default
        if row.get("user_id") is not None:  # the (user_id, building) foreign key
            owned_ids = [b["id"] for b in self.data.get("buildings", []) if b["user_id"] == row["user_id"]]
            if row["building"] not in owned_ids:
                raise RuntimeError(f"foreign key violation: building {row['building']!r}")

    def writes(self, table):
        return [e for e in self.log if e[0] == table and e[1] != "select"]


@contextmanager
def patched(module, **replacements):
    saved = {k: getattr(module, k) for k in replacements}
    for k, v in replacements.items():
        setattr(module, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(module, k, v)


class FakeUpload:
    """Just the parts of starlette's UploadFile the route reads."""

    def __init__(self, name, data, content_type="text/plain"):
        self.filename, self.content_type, self._data = name, content_type, data

    async def read(self):
        return self._data


ACME = {"user_id": "u1", "id": "acme", "name": "Acme Tower", "is_default": False}
DEFAULT = {"user_id": "u1", "id": "default", "name": "Default", "is_default": True}
ZENITH = {"user_id": "u1", "id": "zenith", "name": "Zenith House", "is_default": False}
ELSEWHERE = {"user_id": "u2", "id": "elsewhere", "name": "Elsewhere", "is_default": True}


def fresh(extra=None):
    return FakeSB({"buildings": [DEFAULT, ACME, ZENITH, ELSEWHERE], "documents": extra or []})


def upload(sb, *, user="u1", admin=False, name="manual.txt", data=b"hello", folder="/",
           scope="user", building=None):
    """Call the route function directly. Returns (result, background_tasks); the result is the
    document dict, or the exception the route raised."""
    bg = BackgroundTasks()
    with patched(files, get_supabase_client=lambda: sb, get_user_profile=lambda uid: {"is_admin": admin}):
        try:
            out = run(files.upload_file(background_tasks=bg, file=FakeUpload(name, data),
                                        folder_path=folder, scope=scope, building=building,
                                        user_id=user))
        except Exception as e:  # HTTPException, or a TypeError before the route takes `building`
            out = e
    return out, bg


def is_http(out, code):
    return isinstance(out, HTTPException) and out.status_code == code


def doc_row(**kw):
    row = {"id": "d0", "user_id": "u1", "scope": "user", "folder_path": "/", "file_name": "manual.txt",
           "file_size": 5, "mime_type": "text/plain", "status": "ready",
           "content_hash": files.compute_file_hash(b"hello"), "building": "acme",
           "created_at": "2026-12-20T09:00:00+00:00", "updated_at": "2026-12-20T09:00:00+00:00",
           "error_message": None}
    row.update(kw)
    return row


# ---------------------------------------------------------------------------
print("1. a user-scope upload")
sb = fresh()
out, bg = upload(sb, building="acme")
inserts = sb.writes("documents")
check("t_upload_writes_building: the inserted row carries building='acme'",
      len(inserts) == 1 and inserts[0][1] == "insert" and inserts[0][2].get("building") == "acme",
      (out, inserts))
check("the document that comes back is created, in that building, and one ingestion is queued",
      isinstance(out, dict) and out.get("action") == "created" and out.get("building") == "acme"
      and len(bg.tasks) == 1, (out, len(bg.tasks)))
check("the original blob is stored once", len(sb.stored) == 1, sb.stored)

sb = fresh()
out, bg = upload(sb, building="acme", scope="user")
check("the row's other fields are unchanged (user_id, scope, folder_path, file_name, status)",
      isinstance(out, dict) and out.get("user_id") == "u1" and out.get("scope") == "user"
      and out.get("folder_path") == "/" and out.get("file_name") == "manual.txt"
      and out.get("status") == "pending", out)

sb = fresh()
out, bg = upload(sb, building=None)
inserts = sb.writes("documents")
check("t_upload_default_building: no building given -> no building in the insert (the trigger fills it)",
      len(inserts) == 1 and "building" not in inserts[0][2], inserts)
check("... and the stored row ends up in the account's default building",
      isinstance(out, dict) and out.get("building") == "default", out)

sb = fresh()
out, bg = upload(sb, building="zenith", folder="/boards", name="board.txt")
check("a building and a folder together: both written",
      isinstance(out, dict) and out.get("building") == "zenith" and out.get("folder_path") == "/boards", out)

# ---------------------------------------------------------------------------
print("2. an unknown building is refused, and nothing is written")
for label, kw in (("t_upload_unknown_building: an id the user does not have", dict(building="nope")),
                  ("another account's building", dict(building="elsewhere")),
                  ("an empty string is not 'no building'", dict(building=""))):
    sb = fresh()
    out, bg = upload(sb, **kw)
    check(f"{label}: 422", is_http(out, 422), out)
    check("   no document row written, no blob stored, no ingestion queued",
          sb.writes("documents") == [] and sb.stored == [] and bg.tasks == [],
          (sb.writes("documents"), sb.stored, len(bg.tasks)))
sb = fresh()
out, _ = upload(sb, building="nope")
check("the 422 names the id", isinstance(out, HTTPException) and "nope" in str(out.detail), getattr(out, "detail", out))

# a user with no building row yet owns the default one (ensure_buildings makes it)
sb = FakeSB({"buildings": []})
out, bg = upload(sb, building="default")
check("an account with no buildings yet can still upload to 'default'",
      isinstance(out, dict) and out.get("building") == "default", out)

# ---------------------------------------------------------------------------
print("3. a global upload has no default to fall back on")
sb = fresh()
out, bg = upload(sb, admin=True, scope="global", building=None)
check("t_global_needs_building: global scope with no building -> 422", is_http(out, 422), out)
check("   the message says a building is needed",
      isinstance(out, HTTPException) and "building" in str(out.detail), getattr(out, "detail", out))
check("   nothing written, stored or queued",
      sb.writes("documents") == [] and sb.stored == [] and bg.tasks == [],
      (sb.writes("documents"), sb.stored, len(bg.tasks)))

sb = fresh()
out, bg = upload(sb, user="u1", admin=True, scope="global", building="acme")
inserts = sb.writes("documents")
check("t_global_with_building: the admin's global upload is stored with that building",
      isinstance(out, dict) and out.get("building") == "acme" and out.get("scope") == "global"
      and out.get("user_id") is None, out)
check("   the insert is (user_id NULL, scope global, building acme)",
      len(inserts) == 1 and inserts[0][2].get("user_id") is None and inserts[0][2].get("scope") == "global"
      and inserts[0][2].get("building") == "acme", inserts)

sb = fresh()
out, bg = upload(sb, admin=True, scope="global", building="nope")
check("a global upload to an unknown building -> 422", is_http(out, 422), out)
check("   nothing written", sb.writes("documents") == [], sb.writes("documents"))

sb = fresh()
out, bg = upload(sb, admin=False, scope="global", building=None)
check("a non-admin is still told 403 first (the admin gate comes before the building check)",
      is_http(out, 403), out)
out, bg = upload(sb, admin=False, scope="global", building="acme")
check("a non-admin with a building is 403 too", is_http(out, 403), out)
check("   nothing written", sb.writes("documents") == [], sb.writes("documents"))

# ---------------------------------------------------------------------------
print("4. the same file name and folder under another building")
SAME = b"hello"
CHANGED = b"hello, changed"

sb = fresh([doc_row(building="acme")])
out, bg = upload(sb, building=None, data=SAME)
check("t_reupload_no_building: same content, no building given -> skipped, no conflict",
      isinstance(out, dict) and out.get("action") == "skipped" and out.get("building") == "acme", out)
check("   nothing queued", bg.tasks == [], len(bg.tasks))

sb = fresh([doc_row(building="acme")])
out, bg = upload(sb, building="acme", data=SAME)
check("same content, the same building -> skipped", isinstance(out, dict) and out.get("action") == "skipped", out)

sb = fresh([doc_row(building="acme")])
out, bg = upload(sb, building="zenith", data=SAME)
check("t_reupload_other_building: same content, a different building -> 409", is_http(out, 409), out)
check("   the message names the building it already sits in",
      isinstance(out, HTTPException) and "acme" in str(out.detail), getattr(out, "detail", out))
check("   nothing queued, nothing written", bg.tasks == [] and sb.writes("documents") == [],
      (len(bg.tasks), sb.writes("documents")))

sb = fresh([doc_row(building="acme")])
out, bg = upload(sb, building="zenith", data=CHANGED)
check("changed content under a different building -> 409 as well", is_http(out, 409), out)
check("   the stored document is untouched (no update, no ingestion)",
      sb.writes("documents") == [] and bg.tasks == [], (sb.writes("documents"), len(bg.tasks)))
check("   its building label is still acme", sb.data["documents"][0]["building"] == "acme")

sb = fresh([doc_row(building="acme")])
out, bg = upload(sb, building="acme", data=CHANGED)
upd = sb.writes("documents")
check("changed content, the same building -> updated and re-ingested",
      isinstance(out, dict) and out.get("action") == "updated" and len(bg.tasks) == 1, out)
check("   the update does not touch the building label",
      len(upd) == 1 and "building" not in upd[0][2], upd)

sb = fresh([doc_row(building="acme")])
out, bg = upload(sb, building=None, data=CHANGED)
check("changed content, no building given -> updated in place, label kept",
      isinstance(out, dict) and out.get("action") == "updated" and out.get("building") == "acme", out)

sb = fresh([doc_row(building="acme", scope="global", user_id=None)])
out, bg = upload(sb, admin=True, scope="global", building="zenith", data=SAME)
check("a global document is guarded the same way (different building -> 409)", is_http(out, 409), out)

sb = fresh([doc_row(building="acme")])
out, bg = upload(sb, building="zenith", data=SAME, folder="/elsewhere")
check("the same name in another folder is a new document, in the new building (the dedup key has a folder)",
      isinstance(out, dict) and out.get("action") == "created" and out.get("building") == "zenith", out)

# ---------------------------------------------------------------------------
print("4b. a CSV whose SQL table name another building already holds")
# Two same-named tables would make the agent's CREATE TABLE fail whenever both buildings are ticked.
PUMPS_SD = {"user_id": "u1", "table_name": "acme_pumps", "building": "acme", "document_id": "d0"}
OTHER_USER_SD = {"user_id": "u2", "table_name": "zenith_fans", "building": "elsewhere", "document_id": "d9"}


def fresh_sd(*sd):
    sb = fresh()
    sb.data["structured_data"] = [dict(r) for r in sd]
    return sb


sb = fresh_sd(PUMPS_SD)
out, bg = upload(sb, building="zenith", name="acme_pumps.csv", folder="/z", data=b"tag\nP-9\n")
check("t_csv_table_name_other_building: the same table name under another building -> 409", is_http(out, 409), out)
check("   the message names the table and the building that holds it",
      isinstance(out, HTTPException) and "acme_pumps" in str(out.detail) and "acme" in str(out.detail),
      getattr(out, "detail", out))
check("   nothing written, stored or queued", sb.writes("documents") == [] and sb.stored == [] and bg.tasks == [],
      (sb.writes("documents"), sb.stored, len(bg.tasks)))

sb = fresh_sd(PUMPS_SD)
out, bg = upload(sb, building="zenith", name="ACME Pumps.csv", folder="/z", data=b"tag\nP-9\n")
check("   the name is compared as the table name the file would get ('ACME Pumps.csv' -> acme_pumps)",
      is_http(out, 409), out)

sb = fresh_sd(PUMPS_SD)
out, bg = upload(sb, building=None, name="acme_pumps.csv", folder="/z", data=b"tag\nP-9\n")
check("   no building given = the default building, which is not acme -> 409", is_http(out, 409), out)

sb = fresh_sd(PUMPS_SD)
out, bg = upload(sb, building="acme", name="acme_pumps.csv", folder="/z", data=b"tag\nP-9\n")
check("the same building -> allowed (a re-upload or a second copy stays one building's business)",
      isinstance(out, dict) and out.get("action") == "created", out)

sb = fresh_sd(PUMPS_SD)
out, bg = upload(sb, building="zenith", name="acme_pumps.txt", folder="/z", data=b"tag\nP-9\n")
check("a file that makes no table (not .csv) is not refused", isinstance(out, dict), out)

sb = fresh_sd(OTHER_USER_SD)
out, bg = upload(sb, building="zenith", name="zenith_fans.csv", data=b"tag\nF-1\n")
check("another account's table of that name does not count", isinstance(out, dict), out)

# ---------------------------------------------------------------------------
print("5. over HTTP: the query parameter is called `building`")
param = inspect.signature(files.upload_file).parameters.get("building")
check("upload_file has a `building` parameter, optional (default None)",
      param is not None and getattr(param.default, "default", "x") is None, param)

app = FastAPI()
app.include_router(files.router)
app.dependency_overrides[files.get_current_user] = lambda: "u1"
queued = []
client = TestClient(app, raise_server_exceptions=False)  # a server fault is a 500 to check, not a crash


def post(sb, params, admin=False, name="http.txt", data=b"over http"):
    with patched(files, get_supabase_client=lambda: sb,
                 get_user_profile=lambda uid: {"is_admin": admin},
                 _throttled_ingest=lambda *a, **k: queued.append((a, k))):
        return client.post("/api/files/upload", params=params,
                           files={"file": (name, data, "text/plain")})


sb = fresh()
r = post(sb, {"folder_path": "/", "scope": "user", "building": "acme"})
check("?building=acme -> 200 and the row is labelled acme",
      r.status_code == 200 and r.json().get("building") == "acme"
      and sb.data["documents"][0]["building"] == "acme", (r.status_code, r.text[:200]))

sb = fresh()
r = post(sb, {"folder_path": "/", "scope": "user"})
check("no building parameter -> 200, the default building",
      r.status_code == 200 and r.json().get("building") == "default", (r.status_code, r.text[:200]))

sb = fresh()
r = post(sb, {"building": "nope"})
check("?building=nope -> 422", r.status_code == 422, (r.status_code, r.text[:200]))
check("   and nothing was written", sb.writes("documents") == [])

sb = fresh()
r = post(sb, {"scope": "global"}, admin=True)
check("?scope=global without a building -> 422 (not the database's error)",
      r.status_code == 422 and "building" in r.text, (r.status_code, r.text[:200]))
check("   and nothing was written", sb.writes("documents") == [])

sb = fresh()
r = post(sb, {"scope": "global", "building": "acme"}, admin=True)
check("?scope=global&building=acme as an admin -> 200, global, acme",
      r.status_code == 200 and r.json().get("scope") == "global" and r.json().get("building") == "acme",
      (r.status_code, r.text[:200]))

print("an Excel file becomes one table per sheet: those names are checked too")


def workbook(*sheets):
    import io
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for title in sheets:
        ws = wb.create_sheet(title)
        ws.append(["tag", "qty"])
        ws.append(["P-1", 2])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def held(building, table_name):
    sb = fresh()
    sb.data["structured_data"] = [{"user_id": "u1", "table_name": table_name, "building": building}]
    return sb


for ext in ("xlsx", "xlsm"):
    sb = held("zenith", "asset_register_sheet1")
    r = post(sb, {"building": "acme", "folder_path": "/a"}, name=f"Asset Register.{ext}", data=workbook("Notes", "Sheet1"))
    check(f".{ext}: a sheet whose table another building holds -> 409 naming it",
          r.status_code == 409 and "asset_register_sheet1" in r.text, (r.status_code, r.text[:200]))
    check("   and nothing was written", sb.writes("documents") == [])
sb = held("zenith", "asset_register_sheet1")
r = post(sb, {"building": "acme", "folder_path": "/a"}, name="Asset Register.xlsx", data=workbook("Pumps"))
check("a workbook with other sheet names -> 200", r.status_code == 200, (r.status_code, r.text[:200]))
sb = held("acme", "asset_register_sheet1")
r = post(sb, {"building": "acme", "folder_path": "/a"}, name="Asset Register.xlsx", data=workbook("Sheet1"))
check("the same building's own table -> 200", r.status_code == 200, (r.status_code, r.text[:200]))
sb = held("zenith", "x")
r = post(sb, {"building": "acme"}, name="broken.xlsx", data=b"not a workbook")
check("a file that is no workbook is left to the ingestion, which reports it", r.status_code == 200,
      (r.status_code, r.text[:200]))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all passed")
