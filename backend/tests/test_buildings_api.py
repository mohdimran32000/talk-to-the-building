"""test_buildings_api.py - the buildings API, a chat's locked building set, and the chat's refusal.

Runs offline: the database is an in-memory fake Supabase client and the model never runs.
The routers are async FastAPI functions, called directly.

Run:
    venv/Scripts/python -X utf8 tests/test_buildings_api.py
"""
import asyncio
import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException

from app.models.schemas import MessageCreate, ThreadCreate, ThreadPatch, ThreadResponse
from app.routers import buildings as buildings_router
from app.routers import messages, threads
from app.services import agent_mode as am

FAILS = []

NO_BUILDING = "no building chosen - tick a building for this chat"
LOCKED = "buildings are locked once the chat has a message - open a new chat"


def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {'' if cond else detail}")
    if not cond:
        FAILS.append(name)


def run(coro):
    return asyncio.run(coro)


def raises_http(coro_fn):
    """The HTTPException a router call raises, or None."""
    try:
        run(coro_fn())
    except HTTPException as e:
        return e
    return None


# ---------------------------------------------------------------------------
# A fake Supabase client: in-memory tables, the query-builder steps the routers use.
# Invented ids only - this repository is public.
# ---------------------------------------------------------------------------
class FakeQuery:
    def __init__(self, sb, name):
        self.sb, self.name = sb, name
        self.op, self.payload, self.opts = "select", None, {}
        self.cols, self.filters, self.orders, self.n, self.single = "*", [], [], None, False

    def select(self, cols="*", **kw):
        self.cols = cols
        return self

    def eq(self, col, value):
        self.filters.append((col, value))
        return self

    def order(self, col, desc=False):
        self.orders.append((col, desc))
        return self

    def limit(self, n):
        self.n = n
        return self

    def maybe_single(self):
        self.single = True
        return self

    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def upsert(self, row, *, on_conflict="", ignore_duplicates=False, **kw):
        self.op, self.payload = "upsert", row
        self.opts = {"on_conflict": on_conflict, "ignore_duplicates": ignore_duplicates}
        return self

    def update(self, patch):
        self.op, self.payload = "update", patch
        return self

    def delete(self):
        self.op = "delete"
        return self

    def __getattr__(self, _name):  # or_, in_, ... : a no-op builder step here
        return lambda *a, **k: self

    def _matching(self):
        rows = self.sb.data.setdefault(self.name, [])
        return [r for r in rows if all(r.get(c) == v for c, v in self.filters)]

    def execute(self):
        sb = self.sb
        sb.log.append((self.name, self.op, self.payload, list(self.filters)))
        rows = sb.data.setdefault(self.name, [])
        if self.op in ("insert", "upsert"):
            made = []
            for row in (self.payload if isinstance(self.payload, list) else [self.payload]):
                row = dict(row)
                if self.op == "upsert" and self.opts.get("ignore_duplicates"):
                    keys = [k.strip() for k in self.opts["on_conflict"].split(",") if k.strip()]
                    if keys and any(all(r.get(k) == row.get(k) for k in keys) for r in rows):
                        continue
                sb.fill_defaults(self.name, row)
                rows.append(row)
                made.append(dict(row))
            return SimpleNamespace(data=made)
        if self.op == "update":
            hit = self._matching()
            for r in hit:
                r.update(self.payload)
            return SimpleNamespace(data=[dict(r) for r in hit])
        if self.op == "delete":
            gone = self._matching()
            rows[:] = [r for r in rows if r not in gone]
            return SimpleNamespace(data=[dict(r) for r in gone])
        hit = [dict(r) for r in self._matching()]
        for col, desc in reversed(self.orders):  # the first order() is the main key
            hit.sort(key=lambda r, c=col: (r.get(c) is None, r.get(c)), reverse=desc)
        if self.n is not None:
            hit = hit[: self.n]
        if self.cols.strip() != "*":
            want = [c.strip() for c in self.cols.split(",")]
            hit = [{k: r.get(k) for k in want} for r in hit]
        if self.single:
            return SimpleNamespace(data=hit[0] if hit else None)
        return SimpleNamespace(data=hit)


class FakeSB:
    def __init__(self, data=None, migrated=True):
        self.data = {k: [dict(r) for r in v] for k, v in (data or {}).items()}
        self.log, self.migrated, self.serial = [], migrated, 0

    def table(self, name):
        return FakeQuery(self, name)

    def fill_defaults(self, table, row):
        """What the database fills in on an insert."""
        self.serial += 1
        if table == "threads":
            row.setdefault("id", f"t{self.serial}")
            row.setdefault("title", "New Chat")
            row.setdefault("created_at", "2026-12-21T09:00:00+00:00")
            row.setdefault("updated_at", "2026-12-21T09:00:00+00:00")
            if self.migrated:
                row.setdefault("buildings", [])
        elif table == "messages":
            row.setdefault("id", f"m{self.serial}")
            row.setdefault("created_at", f"2026-12-21T09:00:{self.serial:02d}+00:00")

    def writes(self, table):
        return [e for e in self.log if e[0] == table and e[1] != "select"]


def patched(replacements):
    """Replace attributes on modules ({module: {name: value}}) for the duration of a with-block."""
    class Ctx:
        def __enter__(self_):
            self_.saved = [(m, k, getattr(m, k)) for m, kv in replacements.items() for k in kv]
            for m, kv in replacements.items():
                for k, v in kv.items():
                    setattr(m, k, v)

        def __exit__(self_, *a):
            for m, k, v in self_.saved:
                setattr(m, k, v)
    return Ctx()


def with_client(sb):
    """Make every router's get_supabase_client() return this fake."""
    return patched({threads: {"get_supabase_client": lambda: sb},
                    messages: {"get_supabase_client": lambda: sb},
                    buildings_router: {"get_supabase_client": lambda: sb}})


ACME = {"user_id": "u1", "id": "acme", "name": "Acme Tower", "is_default": False}
ZENITH = {"user_id": "u1", "id": "zenith", "name": "Zenith House", "is_default": False}
DEFAULT = {"user_id": "u1", "id": "default", "name": "Default", "is_default": True}
OTHER = {"user_id": "u2", "id": "elsewhere", "name": "Elsewhere", "is_default": True}


def thread_row(tid="t1", user="u1", buildings=("acme",), **kw):
    row = {"id": tid, "user_id": user, "title": "Chat", "created_at": "2026-12-21T09:00:00+00:00",
           "updated_at": "2026-12-21T09:00:00+00:00"}
    if buildings is not None:
        row["buildings"] = list(buildings)
    row.update(kw)
    return row


# ---------------------------------------------------------------------------
print("1. the pure helpers")


def _raises_value(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


check("t_validate_known: dedupes and keeps the first-seen order",
      threads.validate_buildings(["zenith", "acme", "acme"], ["acme", "zenith"]) == ["zenith", "acme"])
check("t_validate_unknown: an id the user does not own raises ValueError",
      _raises_value(lambda: threads.validate_buildings(["nope"], ["acme", "zenith"])))
check("one unknown id among known ones still raises",
      _raises_value(lambda: threads.validate_buildings(["acme", "nope"], ["acme", "zenith"])))
check("an empty request is an empty set", threads.validate_buildings([], ["acme"]) == [])
check("t_lock: no message -> not locked", threads.buildings_locked(0) is False)
check("t_lock: one message -> locked", threads.buildings_locked(1) is True)
check("t_lock: many messages -> locked", threads.buildings_locked(40) is True)

# ---------------------------------------------------------------------------
print("2. the schemas")
check("ThreadCreate.buildings defaults to []", ThreadCreate().buildings == [])
check("ThreadCreate.buildings does not share one list between instances",
      ThreadCreate().buildings is not ThreadCreate().buildings)
check("ThreadResponse.buildings defaults to [] (a database without the migration still answers)",
      ThreadResponse(**thread_row(buildings=None)).buildings == [])
check("ThreadResponse carries a stored set", ThreadResponse(**thread_row(buildings=["acme"])).buildings == ["acme"])
check("ThreadPatch needs a buildings list", ThreadPatch(buildings=["acme"]).buildings == ["acme"])

# ---------------------------------------------------------------------------
print("3. GET /api/buildings")
sb = FakeSB({"buildings": []})
with with_client(sb):
    out = run(buildings_router.list_buildings(user_id="u1"))
    check("a user with no building gets the default one", out == [{"id": "default", "name": "Default", "is_default": True}], out)
    check("it was stored, once", sb.data["buildings"] == [DEFAULT] and len(sb.writes("buildings")) == 1,
          (sb.data["buildings"], sb.writes("buildings")))
    again = run(buildings_router.list_buildings(user_id="u1"))
    check("asking again returns the same and writes nothing more",
          again == out and len(sb.writes("buildings")) == 1, (again, sb.writes("buildings")))

sb = FakeSB({"buildings": [ZENITH, DEFAULT, ACME, OTHER]})
with with_client(sb):
    out = run(buildings_router.list_buildings(user_id="u1"))
    check("default first, then by name", [b["id"] for b in out] == ["default", "acme", "zenith"], out)
    check("each entry is exactly id, name, is_default (no user id leaks)",
          all(set(b) == {"id", "name", "is_default"} for b in out), out)
    check("another user's building is not listed", "elsewhere" not in [b["id"] for b in out], out)
    check("a user who already has buildings gets no write", sb.writes("buildings") == [], sb.writes("buildings"))
    other = run(buildings_router.list_buildings(user_id="u2"))
    check("the other user sees only their own", [b["id"] for b in other] == ["elsewhere"], other)

# ---------------------------------------------------------------------------
print("4. POST /api/threads")
sb = FakeSB({"buildings": [DEFAULT, ACME, ZENITH, OTHER]})
with with_client(sb):
    made = run(threads.create_thread(ThreadCreate(title="Pumps", buildings=["zenith", "acme", "zenith"]), user_id="u1"))
    check("the chosen set is stored, deduped, in the order given", made["buildings"] == ["zenith", "acme"], made)
    check("the reply fits ThreadResponse", ThreadResponse(**made).buildings == ["zenith", "acme"], made)

    n_before = len(sb.data["threads"])
    err = raises_http(lambda: threads.create_thread(ThreadCreate(buildings=["acme", "nope"]), user_id="u1"))
    check("an unknown building is 422", err is not None and err.status_code == 422, err)
    check("and nothing was created", len(sb.data["threads"]) == n_before)

    err = raises_http(lambda: threads.create_thread(ThreadCreate(buildings=["elsewhere"]), user_id="u1"))
    check("another user's building is 422 too", err is not None and err.status_code == 422, err)

    plain = run(threads.create_thread(ThreadCreate(title="Plain"), user_id="u1"))
    check("no buildings given -> an empty set", plain["buildings"] == [], plain)
    check("and the insert names no buildings column (so an un-migrated table still takes it)",
          all("buildings" not in e[2] for e in sb.writes("threads")[-1:]), sb.writes("threads")[-1])

sb = FakeSB({"buildings": []})
with with_client(sb):
    made = run(threads.create_thread(ThreadCreate(buildings=["default"]), user_id="u1"))
    check("a first-time user can tick the default building", made["buildings"] == ["default"], made)

sb = FakeSB({"buildings": []}, migrated=False)
with with_client(sb):
    made = run(threads.create_thread(ThreadCreate(title="Old schema"), user_id="u1"))
    check("before the migration, a thread without buildings still comes back as a ThreadResponse",
          ThreadResponse(**made).buildings == [], made)

# ---------------------------------------------------------------------------
print("5. PATCH /api/threads/{id}")
sb = FakeSB({"buildings": [DEFAULT, ACME, ZENITH, OTHER],
             "threads": [thread_row("t1", buildings=["acme"]), thread_row("t2", buildings=["acme"]),
                         thread_row("t3", user="u2", buildings=[])],
             "messages": [{"id": "m1", "thread_id": "t2", "user_id": "u1", "role": "user", "content": "hi"}]})
with with_client(sb):
    out = run(threads.patch_thread("t1", ThreadPatch(buildings=["zenith", "acme", "zenith"]), user_id="u1"))
    check("an empty chat takes a new set (deduped, order kept)", out["buildings"] == ["zenith", "acme"], out)
    check("the stored row changed", sb.data["threads"][0]["buildings"] == ["zenith", "acme"], sb.data["threads"][0])

    out = run(threads.patch_thread("t1", ThreadPatch(buildings=[]), user_id="u1"))
    check("an empty set is allowed while the chat is empty (the chat refuses to send it)",
          out["buildings"] == [] and sb.data["threads"][0]["buildings"] == [], out)

    wrote = len(sb.writes("threads"))
    err = raises_http(lambda: threads.patch_thread("t2", ThreadPatch(buildings=["zenith"]), user_id="u1"))
    check("t_locked: a chat with a message is 409 with the exact words",
          err is not None and err.status_code == 409 and err.detail == LOCKED, err and (err.status_code, err.detail))
    check("and its set is untouched", sb.data["threads"][1]["buildings"] == ["acme"] and
          len(sb.writes("threads")) == wrote, sb.data["threads"][1])

    err = raises_http(lambda: threads.patch_thread("t1", ThreadPatch(buildings=["nope"]), user_id="u1"))
    check("an unknown building is 422", err is not None and err.status_code == 422, err)
    check("and nothing changed", sb.data["threads"][0]["buildings"] == [], sb.data["threads"][0])

    err = raises_http(lambda: threads.patch_thread("t3", ThreadPatch(buildings=["acme"]), user_id="u1"))
    check("another user's chat is 404", err is not None and err.status_code == 404, err)
    err = raises_http(lambda: threads.patch_thread("nope", ThreadPatch(buildings=["acme"]), user_id="u1"))
    check("a chat that does not exist is 404", err is not None and err.status_code == 404, err)

# ---------------------------------------------------------------------------
print("6. send_message: no building, no answer")
CALLS = []


def fake_stream_response(**kw):
    CALLS.append(kw)
    yield ("token", "Six pumps.")
    yield ("done", "")


def drain(response):
    async def go():
        return [e async for e in response.body_iterator]
    return run(go())


def sentinel_stream_response(**kw):
    raise AssertionError("stream_response was called for a chat with no building")


sb = FakeSB({"threads": [thread_row("t1", buildings=[]), thread_row("t9", buildings=None)],
             "messages": [], "documents": [], "structured_data": []})
with with_client(sb), patched({messages: {"stream_response": sentinel_stream_response}}):
    err = raises_http(lambda: messages.send_message("t1", MessageCreate(content="how many FCUs?"), user_id="u1"))
    check("t_empty_set_refused: 400 with the exact words",
          err is not None and err.status_code == 400 and err.detail == NO_BUILDING,
          err and (err.status_code, err.detail))
    check("the refused question was not stored (a stored message would lock the chat with no building)",
          sb.writes("messages") == [] and sb.data["messages"] == [], sb.writes("messages"))
    err = raises_http(lambda: messages.send_message("t9", MessageCreate(content="how many FCUs?"), user_id="u1"))
    check("a thread row with no buildings column at all is refused the same way",
          err is not None and err.status_code == 400 and err.detail == NO_BUILDING, err)

CALLS.clear()
sb = FakeSB({"threads": [thread_row("t1", buildings=["acme", "zenith"])],
             "messages": [], "documents": [], "structured_data": []})
with with_client(sb), patched({messages: {"stream_response": fake_stream_response}}):
    resp = run(messages.send_message("t1", MessageCreate(content="how many pumps?"), user_id="u1"))
    events = drain(resp)
    check("t_buildings_forwarded: stream_response receives the chat's set",
          len(CALLS) == 1 and CALLS[0].get("buildings") == ["acme", "zenith"], CALLS)
    check("the rest of the call is unchanged", CALLS[0]["thread_id"] == "t1" and CALLS[0]["user_id"] == "u1"
          and CALLS[0]["messages"] == [{"role": "user", "content": "how many pumps?"}], CALLS[0])
    check("the answer streams and is stored",
          any('"token"' in str(e) for e in events)
          and [m["role"] for m in sb.data["messages"]] == ["user", "assistant"], (events, sb.data["messages"]))


def error_stream_response(**kw):
    yield ("error", "building filtering needs agent mode; the agent model cannot start: no key")
    yield ("token", "must not be sent")


sb = FakeSB({"threads": [thread_row("t1", buildings=["acme"])],
             "messages": [], "documents": [], "structured_data": []})
with with_client(sb), patched({messages: {"stream_response": error_stream_response}}):
    events = [json.loads(e) for e in drain(run(messages.send_message("t1", MessageCreate(content="q"),
                                                                       user_id="u1")))]
    check("t_error_event: an ('error', text) event from stream_response reaches the screen, then done, then stops",
          [e.get("type") for e in events] == ["error", "done"]
          and "building filtering needs agent mode" in events[0].get("content", ""), events)
    check("   no assistant message is stored", [m["role"] for m in sb.data["messages"]] == ["user"],
          sb.data["messages"])

# ---------------------------------------------------------------------------
print("7. the agent path takes the set and hands it to agent mode's context (Task 4)")
sig = inspect.signature(am.stream_agent)
check("stream_agent has buildings=None as its last parameter",
      list(sig.parameters)[-1] == "buildings" and sig.parameters["buildings"].default is None, sig)
real_from_db = am.AgentContext.from_database
given = []
am.AgentContext.from_database = classmethod(lambda cls, user_id, sb_, buildings=None: given.append(buildings) or
                                             am.AgentContext(user_id="u1", supabase_client=None, tables=[], cards=[],
                                                             documents=[]))
try:
    class OneShot:
        def start(self, system, msgs):
            pass

        def step(self, allow_tools):
            return am.Turn(text="Fine.", tool_calls=[])

        def add_tool_results(self, results):
            pass

    out = list(am.stream_agent([{"role": "user", "content": "q"}], "u1", None, adapter=OneShot(), buildings=["acme"]))
    check("a call with buildings runs as before", out == [("token", "Fine."), ("done", "")], out)
    check("and the set reaches the context", given == [["acme"]], given)
finally:
    am.AgentContext.from_database = real_from_db

# ---------------------------------------------------------------------------
print("8. the routes are wired into the app")
from app.main import app  # noqa: E402

paths = app.openapi()["paths"]
check("GET /api/buildings is served", "get" in paths.get("/api/buildings", {}), sorted(paths))
check("PATCH /api/threads/{thread_id} is served", "patch" in paths.get("/api/threads/{thread_id}", {}), sorted(paths))

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
