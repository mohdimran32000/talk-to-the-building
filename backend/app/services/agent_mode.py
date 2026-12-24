"""Agent mode — ON by default since v1.5; AGENT_MODE=0 (or false / off / no) returns the classic
pipeline (table router, SQL verifying loop, answer rules) exactly as it was.

One model answers in one conversation. It is shown an INDEX (one line per table, one line per
document folder) and four read-only tools, and decides for itself where to look:

    describe_table(name)          columns, sample values, the table card's facts and joins
    run_sql(query)                one read-only DuckDB SELECT over every table
    search_docs(query, per_folder)  the app's own hybrid search (+ reranker): the top 8 excerpts, or
                                  the best one from every folder at once (agent_search.py)
    read_document(name, offset)   a document's text, in parts

There is no table router, no SQL verifying loop and none of the answer-rule blocks: whatever the
model needs to know about the data is meant to live in the data (table cards, manifests). The
model is named by AGENT_MODEL — "anthropic:<model id>" (ANTHROPIC_API_KEY; the default is
DEFAULT_AGENT_MODEL), "gemini:<model id>" (the app's Google key) or "openrouter:<model id>"
(OPENROUTER_API_KEY; every request carries a provider rule that refuses low-precision and
data-retaining hosts). Bounded by AGENT_MAX_STEPS tool calls (default 16) and AGENT_TIME_BUDGET_S
seconds (default 180); then the model must answer with what it has. If the model cannot be built
from the configuration (no key, no SDK), the chat path falls back to the classic pipeline and logs
a warning - unless the chat names buildings, which the classic pipeline does not narrow to: then the
chat gets an error event instead - see openai_client.stream_response.
"""
import contextvars
import difflib
import inspect
import json
import logging
import os
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

import duckdb

logger = logging.getLogger(__name__)

DEFAULT_MAX_STEPS = 16
DEFAULT_TIME_BUDGET_S = 180.0
DEFAULT_AGENT_MODEL = "anthropic:claude-sonnet-5-6"
AGENT_MODE_OFF = ("0", "false", "off", "no")
SQL_ROW_CAP = 200
# Where cells are cut: the first (length, total characters) pair whose total the result's cells fit in,
# else CELL_CAP_LAST. A small result shows its long notes whole; a big one keeps its rows and says what
# it cut.
CELL_CAPS = ((4_000, 8_000), (1_000, 8_000), (300, 18_000))
CELL_CAP_LAST = 120
SQL_OUT_CAP = 20_000
DESCRIBE_CAP = 8_000
# Up to DESCRIBE_FULL tables are described in full; more, up to DESCRIBE_MAX_TABLES, in short form.
DESCRIBE_FULL = 3
DESCRIBE_MAX_TABLES = 12
DESCRIBE_MANY_CAP = 24_000
# Passages a search shows the model. Over 66 questions the ranker (Gemini Decision 2) had the passage
# with the answer in its first 4 for 58, first 8 for 64 and first 12 for all 66.
DOC_TOP_K = 12
# A found passage is shown whole up to this length, which covers every text passage the app cuts (500
# words); only a piece of a wide table can be longer, and that shows the parts that match the query
# (agent_search.focus_excerpt). The first 1,500 characters alone cut 97 % of text passages, and hid
# the needed fact in 38 % of 1,024 known cases; at 6,000 it is hidden in 1 %.
EXCERPT_CAP = 6_000
# search_docs(per_folder=true): one excerpt per folder, at most this many folders and characters. The
# stronger half of the matches gets twice the room of the weaker half.
SWEEP_FOLDERS = 60
SWEEP_OUT_CAP = 40_000
SWEEP_EXCERPT_CAP = 1_500
SWEEP_NAMES_CAP = 3_000  # characters for each list of folders not shown
READ_LINES = 400
HOLDS_CAP = 160
# The tool calls one model turn asks for run at the same time, at most this many at once.
TOOL_WORKERS = 4
# Rows go into DuckDB as multi-row INSERTs of at most this many values (row by row took ~10 s for
# ~21k rows; this takes ~3 s, measured on the same data with identical contents).
INSERT_VALUES = 10_000
# A user's loaded database is kept between questions until their tables change, and never longer
# than this - structured_data has no updated_at, so an edit made in place would not show in the key.
DATA_CACHE_MAX_AGE_S = 600.0
# ... and at most this many building sets are kept per user (the least recently used goes first).
DATA_CACHE_SLOTS_PER_USER = 3
# The tables are read in parts: all of them in one request (463 tables, 17 MB) took 4 s warm, half of what
# the database allows, and a slow moment ended the question. In parts the slowest takes about 1.5 s.
TABLES_PER_READ = 60
ROWS_PER_READ = 3_000
TABLE_READS_AT_ONCE = 3
# Characters of column names in the reply to a failed query: per table, and in all.
HINT_COLUMNS_CAP = 1_200
HINT_CAP = 2_500

OPENROUTER_URL = "https://openrouter.ai/api/v1"
# Quality and safety are enforced per request rather than by trusting one host's name: no fp4/int4
# hosts, no host that stores or trains on prompts, zero data retention, cheapest host that passes.
OPENROUTER_PROVIDER = {"quantizations": ["fp8", "bf16", "fp16"], "data_collection": "deny",
                       "zdr": True, "sort": "price", "allow_fallbacks": True}

# Claude, $ per million tokens: (input, output, cache read, 5-minute cache write). The adapter prices
# every call itself so a measurement run's spend cap never has to guess. Only models listed here run.
ANTHROPIC_PRICES = {"claude-sonnet-5-6": (2.00, 10.00, 0.10, 2.50),
                    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
                    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00)}
ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")
ANTHROPIC_MAX_TOKENS = 16_000


def agent_mode_enabled() -> bool:
    return os.environ.get("AGENT_MODE", "").strip().lower() not in AGENT_MODE_OFF


# ---------------------------------------------------------------------------
# The index and the prompt
# ---------------------------------------------------------------------------
def _one_line(text, cap: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= cap else text[:cap - 1].rstrip() + "…"


def build_index(cards, tables, documents, building_of: Optional[dict] = None,
                buildings: Optional[list] = None) -> str:
    """One line per table (name · rows · what it holds · identifier) and one per document folder.

    `building_of` maps table names, document folders (and, to tell apart two buildings' folders of
    the same name, document ids) to a building name; `buildings` is the ticked buildings' names.
    When two or more are ticked (or `building_of` names two or more), each table line ends
    ` · building: <name>`, the documents group by building and folder, and each ticked building
    that holds nothing gets one line `<name>: no tables or documents` - so a building with no data
    is said, not silently missing. With one building or none the index is exactly the
    single-building one."""
    building_of = building_of or {}
    ticked = list(dict.fromkeys(buildings or []))
    several = len(set(building_of.values())) >= 2 or len(ticked) >= 2
    by_table = {c.get("table"): c for c in cards or []}
    lines = ["TABLES (name · rows · what it holds · identifier column):"]
    for t in sorted(tables, key=lambda t: t["table_name"]):
        name = t["table_name"]
        card = by_table.get(name, {})
        rows = t.get("row_count")
        if rows is None:
            rows = len(t.get("rows") or [])
        line = f"- {name} · {rows} rows"
        holds = _one_line(card.get("holds") or card.get("one_row_is") or "", HOLDS_CAP)
        if holds:
            line += f" · {holds}"
        if card.get("identifier_column"):
            line += f" · id: {card['identifier_column']}"
        if several and building_of.get(name):
            line += f" · building: {building_of[name]}"
        lines.append(line)
    folders = {}
    for d in documents or []:
        folder = d.get("folder_path") or "/"
        key = (building_of.get(d.get("id")) or building_of.get(folder) or "", folder) if several else folder
        folders.setdefault(key, []).append(d["file_name"])
    if folders:
        lines.append("")
        lines.append("DOCUMENTS (building · folder: files):" if several else "DOCUMENTS (folder: files):")
        for key in sorted(folders):
            label = f"{key[0]} · {key[1]}" if several else key
            lines.append(f"{label}: {', '.join(sorted(folders[key]))}")
    if several:
        held = set(building_of.values())
        empty = [b for b in ticked if b not in held]
        if empty:
            lines.append("")
            lines += [f"{b}: no tables or documents" for b in empty]
    return "\n".join(lines)


_ONE_BUILDING = "You answer questions about one building from its records: data tables and documents."
_SEVERAL_BUILDINGS = ("You answer questions about several buildings from their records: data tables and "
                      "documents. Buildings in this chat: {names}.")
_RULE_SEVERAL = ("\n{n}. Several buildings: give every count or list per building, naming the building on every "
                 "figure, then the total. When a building's records hold a settled or ruled figure for a count "
                 "(an owner ruling, or a settled count in its count or reconciliation tables), use that figure "
                 "and name its source; never settle a disagreement yourself. Only when no settled figure exists: "
                 "use the count two or more of its documents agree on and name the source; with no such majority "
                 "give each source's figure and a total for each.")
_RULE_WIDER = ("\n5. Look wider than the first match. Find a room by its number and by its name, in every system's "
               "tables. For a warranty or period that runs from an event (delivery, handover, commissioning), look "
               "up that event's date. For what a change or outage affects, follow what it feeds and what monitors "
               "or controls it; for a BMS, read its sequence of operation as well as its point list. Any total "
               "across rows or tables comes from one run_sql, never from adding by hand.")


def wider_look_on() -> bool:
    """AGENT_WIDER_LOOK=1 adds rule 5 (look wider). Off by default: the prompt is then unchanged."""
    return os.environ.get("AGENT_WIDER_LOOK", "").strip().lower() in ("1", "true", "yes", "on")


_PROMPT = """{intro}
{today}

The INDEX below lists every table (rows, what it holds, its identifier column) and every document by folder.
Tools: describe_table (columns, sample values, notes, joins), run_sql (one read-only DuckDB SELECT over any tables), search_docs (the best-matching document excerpts), read_document (a document's text by name, in parts).
You may make at most {max_steps} tool calls; then you must answer.

Rules:
1. Start from the index to choose where to look; describe a table before you query it. When the answer is spread over many folders or tables (every warranty, every contractor), do not go folder by folder: search_docs with per_folder=true returns the best excerpt from every folder in one call, describe_table takes up to {max_tables} names, and one run_sql reads similar tables together with UNION ALL BY NAME.
2. Use run_sql for every count, total and list - never count from excerpts. A RESULT SHAPE line states how many rows exist and how many you were shown; never describe rows you were not shown.
3. Name the table or document each figure comes from, in plain words. When records disagree, give each figure with its source.
4. Say something is not recorded only after checking both the tables and the documents.{rule_wider}{rule_several}

Answer in plain markdown, never HTML. Copy identifiers exactly as printed.

INDEX
{index}"""


def system_prompt(index: str, max_steps: int, building_names: Optional[list] = None) -> str:
    """The agent's system prompt. Two or more building names make it a several-buildings prompt (its
    first line names them, and rule 5 asks for per-building figures); one name or none leaves it
    exactly the single-building prompt."""
    from datetime import date
    several = building_names is not None and len(building_names) >= 2
    wider = wider_look_on()
    return _PROMPT.format(intro=_SEVERAL_BUILDINGS.format(names=", ".join(building_names)) if several
                          else _ONE_BUILDING,
                          today=f"Today's date is {date.today().isoformat()}.",
                          max_steps=max_steps, max_tables=DESCRIBE_MAX_TABLES, index=index,
                          rule_wider=_RULE_WIDER if wider else "",
                          rule_several=_RULE_SEVERAL.format(n=6 if wider else 5) if several else "")


TOOLS = [
    {"name": "describe_table",
     "description": "Columns with types and sample values, what the table holds, its notes and joins. "
                    f"Up to {DESCRIBE_MAX_TABLES} table names separated by commas (more than {DESCRIBE_FULL}: short form).",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "table name(s) from the index"}}, "required": ["name"]}},
    {"name": "run_sql",
     "description": f"Run ONE read-only DuckDB SELECT (or WITH ... SELECT) over any tables. Returns at most "
                    f"{SQL_ROW_CAP} rows plus a RESULT SHAPE line. Quote names that contain spaces.",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "the SQL"}}, "required": ["query"]}},
    {"name": "search_docs",
     "description": f"Search every document; returns the {DOC_TOP_K} best-matching excerpts, each with its document. "
                    "With per_folder=true: the best excerpt from every folder instead, for questions that span many "
                    "systems or manuals.",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "what to look for, in words"},
         "per_folder": {"type": "boolean", "description": "true = one excerpt from every folder (default false)"}},
         "required": ["query"]}},
    {"name": "read_document",
     "description": f"Read a document from the index by file name (or folder/file name), {READ_LINES} lines "
                    "at a time from line `offset`.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "file name from the index"},
         "offset": {"type": "integer", "description": "1-based line to start at (default 1)"}},
         "required": ["name"]}},
]


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------
_CLAUSES = frozenset("""SELECT FROM WHERE GROUP ORDER HAVING LIMIT OFFSET UNION INTERSECT EXCEPT JOIN LEFT RIGHT FULL INNER
OUTER CROSS ON USING AND OR NOT IN IS NULL LIKE ILIKE BETWEEN CASE WHEN THEN ELSE END AS BY WITH VALUES DISTINCT ALL""".split())
_STARTS = re.compile(r"^\s*(\(\s*)*(SELECT|WITH|FROM|VALUES)\b", re.I)


def _one_select(con, sql: str) -> bool:
    """True when DuckDB's own parser reads `sql` as exactly one SELECT. Asking the parser, rather than
    looking for forbidden words, lets a column or alias be called `load` or `set`."""
    statements = con.extract_statements(sql)
    return len(statements) == 1 and statements[0].type == duckdb.StatementType.SELECT


def _rows_as_text(col_names: list, rows: list) -> tuple:
    """(one line per row, a line naming what was cut or ""). Cells are cut only as much as CELL_CAPS
    asks - and never silently: a note cut without a word reads as the whole note."""
    texts = [["" if v is None else str(v).replace("\n", " ") for v in row] for row in rows]
    cap = next((c for c, total in CELL_CAPS if sum(min(len(t), c) for row in texts for t in row) <= total),
               CELL_CAP_LAST)
    cut = {}
    for row in texts:
        for i, t in enumerate(row):
            if len(t) > cap:
                row[i] = t[:cap - 1] + "…"
                cut[col_names[i]] = cut.get(col_names[i], 0) + 1
    said = (f"({sum(cut.values())} cells cut at {cap} characters, in: {', '.join(cut)}. "
            "To read them whole, ask for fewer rows or columns.)") if cut else ""
    return [" | ".join(row) for row in texts], said


def _printed_columns(cols: list, rows: list, types_: dict) -> dict:
    """{column: (companion name, text cells)} for each numeric column that also holds text. Such a
    column loads as numbers, so a cell like '100A (Set @ 63A)' becomes NULL there; the companion
    column carries every cell as printed."""
    from app.services.sql_tool import _loaded_value
    taken, out = {c.lower() for c in cols}, {}
    for c in cols:
        if types_[c] != "DOUBLE":
            continue
        n = sum(1 for r in rows if str(r.get(c) if r.get(c) is not None else "").strip()
                and _loaded_value(r.get(c), "DOUBLE") is None)
        if not n:
            continue
        name = f"{c}_as_printed"
        while name.lower() in taken:
            name += "_text"
        taken.add(name.lower())
        out[c] = (name, n)
    return out


def _insert_rows(con, name: str, cols: list, vals: list):
    """Load rows as multi-row INSERTs, in order. Same values and types as one INSERT per row."""
    if not vals:
        return
    row = "(" + ", ".join("?" * len(cols)) + ")"
    per = max(1, INSERT_VALUES // max(1, len(cols)))
    for i in range(0, len(vals), per):
        chunk = vals[i:i + per]
        con.execute(f'INSERT INTO "{name}" VALUES ' + ", ".join([row] * len(chunk)),
                    [v for r in chunk for v in r])


def _table_parts(stamp: list) -> list:
    """The tables' ids in groups small enough to be read well inside the database's time limit."""
    parts, rows = [], 0
    for s in stamp:
        n = s.get("row_count") or 0
        if not parts or len(parts[-1]) >= TABLES_PER_READ or rows + n > ROWS_PER_READ:
            parts.append([])
            rows = 0
        parts[-1].append(s["id"])
        rows += n
    return parts


class _DataCache:
    """Each user's tables and their loaded database, kept between questions. An entry is kept per
    (user id, sorted building set) - see AgentContext.from_database - so two chats with different
    buildings never share a database. The key is the structured_data rows that set reads (id, name,
    row count, created_at): any upload, delete or re-upload changes it. A changed key, or an entry
    older than DATA_CACHE_MAX_AGE_S, means a fresh read.

    Memory is bounded: every write drops that user's other slots older than DATA_CACHE_MAX_AGE_S and
    keeps at most DATA_CACHE_SLOTS_PER_USER of them (the least recently used goes). A dropped slot's
    database is closed only when no question holds it - `entry` checks a slot out, `release` hands it
    back - and its lock can be taken without waiting; otherwise only the reference is dropped and the
    database goes when its last question does."""

    def __init__(self):
        self._lock, self._by_user = threading.Lock(), {}

    @staticmethod
    def _owner(slot):
        return slot[0] if isinstance(slot, tuple) and slot else slot

    def entry(self, user_id, key, load_tables) -> dict:
        """`user_id` is the entry's slot: (user id, sorted building ids) from from_database. The entry
        comes back checked out; hand it back with `release` when the question ends."""
        with self._lock:
            e = self._by_user.get(user_id)
            if e and e["key"] == key and time.monotonic() - e["at"] < DATA_CACHE_MAX_AGE_S:
                e["used"], e["users"] = time.monotonic(), e["users"] + 1
                return e
        tables = load_tables()  # the slow read happens outside the lock
        now = time.monotonic()
        e = {"key": key, "at": now, "used": now, "users": 1, "tables": tables, "con": None,
             "lock": threading.Lock()}
        with self._lock:
            replaced = self._by_user.pop(user_id, None)  # the same slot's stale entry
            dropped = [replaced] if replaced is not None else []
            self._by_user[user_id] = e
            owner = self._owner(user_id)
            mine = [s for s in self._by_user if s != user_id and self._owner(s) == owner]
            for s in mine:
                if now - self._by_user[s]["at"] >= DATA_CACHE_MAX_AGE_S:
                    dropped.append(self._by_user.pop(s))
            mine = sorted((s for s in mine if s in self._by_user), key=lambda s: self._by_user[s]["used"])
            while len(mine) + 1 > DATA_CACHE_SLOTS_PER_USER:
                dropped.append(self._by_user.pop(mine.pop(0)))
            idle = [d for d in dropped if d["users"] <= 0]
        for d in idle:
            self._close(d)
        return e

    def release(self, e):
        """A question is done with its entry (see `entry`)."""
        if e is None:
            return
        with self._lock:
            e["users"] = max(0, e.get("users", 0) - 1)

    @staticmethod
    def _close(e):
        """Close a dropped entry's database if nothing is building or using it; else leave it."""
        if e.get("con") is None or not e["lock"].acquire(blocking=False):
            return
        try:
            con, e["con"] = e["con"], None
            try:
                con.close()
            except Exception as err:  # noqa: BLE001 - freeing memory must never fail a question
                logger.warning("agent mode: closing a dropped database failed (%s)", err)
        finally:
            e["lock"].release()

    def clear(self):
        with self._lock:
            self._by_user.clear()


_DATA_CACHE = _DataCache()


class AgentContext:
    """The data one question can see — this user's tables, cards and documents — and the tools."""

    def __init__(self, user_id, supabase_client, tables, cards, documents,
                 retrieve: Optional[Callable] = None, reader: Optional[Callable] = None,
                 sql_timeout: Optional[float] = None, cache_entry: Optional[dict] = None,
                 buildings: Optional[list] = None, building_names: Optional[dict] = None):
        self.user_id, self.sb = user_id, supabase_client
        self.tables, self.cards, self.documents = tables or [], cards or [], documents or []
        # The chat's ticked building ids (None = no narrowing) and every building's id -> name.
        self.buildings: Optional[list] = list(buildings) if buildings is not None else None
        self.building_names: dict = dict(building_names or {})
        self._retrieve, self._reader = retrieve, reader
        self._search_buildings = None  # a test's stand-in for agent_search.search_buildings
        self.sql_timeout = sql_timeout
        self._con = None
        self._entry = cache_entry
        self._con_lock = cache_entry["lock"] if cache_entry is not None else threading.Lock()

    @classmethod
    def from_database(cls, user_id, supabase_client, buildings: Optional[list] = None):
        """This user's data. The table rows (the slow part) are read only when the user's tables
        have changed since the last question; cards and documents are read every time.

        `buildings` is the chat's ticked building ids. None narrows nothing (old callers, the evals);
        otherwise tables and documents are read for those buildings only, the cards are kept only for
        the tables loaded, and the building names are read for the index."""
        from app.services.db_read import read_rows
        from app.services.sql_tool import _load_table_cards

        def scoped(query):
            return query if buildings is None else query.in_("building", list(buildings))

        def load_tables():
            def part(ids):
                return read_rows(lambda: scoped(
                    supabase_client.table("structured_data").select("table_name, columns, rows, row_count, building")
                    .eq("user_id", user_id)).in_("id", ids), "the tables")
            parts = _table_parts(stamp)
            place = {s["table_name"]: i for i, s in enumerate(stamp)}  # the order the list came in
            with ThreadPoolExecutor(max_workers=TABLE_READS_AT_ONCE) as pool:
                return sorted((t for found in pool.map(part, parts) for t in found),
                              key=lambda t: place[t["table_name"]])

        stamp = read_rows(lambda: scoped(
            supabase_client.table("structured_data").select("id, table_name, row_count, created_at")
            .eq("user_id", user_id)).order("table_name"), "the list of tables")
        key = tuple((s.get("id"), s.get("table_name"), s.get("row_count"), str(s.get("created_at")))
                    for s in stamp)
        documents = read_rows(lambda: scoped(
            supabase_client.table("documents").select("id, file_name, folder_path, building")
            .eq("user_id", user_id)), "the list of documents")
        entry = _DATA_CACHE.entry((user_id, tuple(sorted(buildings or []))), key, load_tables)
        cards = _load_table_cards(user_id, supabase_client)
        names = {}
        if buildings is not None:
            loaded = {t["table_name"] for t in entry["tables"]}
            cards = [c for c in cards if c.get("table") in loaded]
            names = {b["id"]: b["name"] for b in read_rows(
                lambda: supabase_client.table("buildings").select("id, name").eq("user_id", user_id), "the buildings")}
        ctx = cls(user_id, supabase_client, entry["tables"], cards, documents, cache_entry=entry,
                  buildings=buildings, building_names=names)
        ctx._entry_out = True  # checked out by entry(); release() hands it back
        return ctx

    def release(self):
        """The question is done: hand the kept database back to the cache (see _DataCache)."""
        entry, self._entry_out = (self._entry if getattr(self, "_entry_out", False) else None), False
        _DATA_CACHE.release(entry)

    def building_labels(self):
        """(building_of, ticked names) for build_index and system_prompt when two or more buildings
        are ticked; (None, None) otherwise, which leaves the index and prompt single-building."""
        ticked = list(dict.fromkeys(self.buildings or []))
        if len(ticked) < 2:
            return None, None

        def name(b):
            return self.building_names.get(b) or b

        of = {t["table_name"]: name(t["building"]) for t in self.tables if t.get("building")}
        for d in self.documents:
            if d.get("building"):
                of[d.get("folder_path") or "/"] = name(d["building"])
                of[d["id"]] = name(d["building"])
        return of, [name(b) for b in ticked]

    def prefetch(self):
        """Start loading the database now, while the model reads the question."""
        def warm():
            try:
                self._connection()
            except Exception as e:  # noqa: BLE001 - run_sql meets the same error and reports it
                logger.warning("agent mode: loading the database early failed (%s: %s)", type(e).__name__, e)
        threading.Thread(target=warm, daemon=True, name="agent-db").start()

    # -- dispatch -----------------------------------------------------------
    def call_tool(self, name: str, args: dict) -> str:
        method = {t["name"]: getattr(self, t["name"]) for t in TOOLS}.get(name)
        if method is None:
            return f"ERROR - unknown tool {name!r}. Tools: {', '.join(t['name'] for t in TOOLS)}."
        accepted = inspect.signature(method).parameters
        try:
            return method(**{k: v for k, v in (args or {}).items() if k in accepted})
        except Exception as e:  # noqa: BLE001 - a tool failure is the model's to read, never a crash
            logger.warning("agent mode: %s failed: %s: %s", name, type(e).__name__, e)
            return f"ERROR - {name} failed: {type(e).__name__}: {e}"

    # -- SQL ----------------------------------------------------------------
    def _connection(self):
        """The loaded in-memory database, built once. A turn's queries run at the same time, so each
        one takes its own cursor (a DuckDB connection is not shared across threads) and the first
        build is locked."""
        with self._con_lock:
            return self._build_connection()

    def _build_connection(self):
        if self._con is None and self._entry is not None and self._entry["con"] is not None:
            self._con = self._entry["con"]
        if self._con is None:
            from app.services.sql_tool import _infer_column_types, _loaded_value
            con = duckdb.connect(":memory:")
            for t in self.tables:
                cols, rows = t["columns"], t.get("rows") or []
                if not rows:
                    continue
                types_ = _infer_column_types(cols, rows)
                printed = _printed_columns(cols, rows, types_)
                # (name in the database, source column, type): a companion sits right after its column.
                layout = [x for c in cols for x in
                          [(c, c, types_[c])] + ([(printed[c][0], c, "VARCHAR")] if c in printed else [])]
                con.execute(f'CREATE TABLE "{t["table_name"]}" ('
                            + ", ".join(f'"{name}" {type_}' for name, _, type_ in layout) + ")")
                _insert_rows(con, t["table_name"], [name for name, _, _ in layout],
                             [[_loaded_value(r.get(c), type_) for _, c, type_ in layout] for r in rows])
            # No file, network or extension access from model-written SQL, and it cannot be undone.
            con.execute("SET enable_external_access = false")
            con.execute("SET lock_configuration = true")
            self._con = con
            if self._entry is not None:
                self._entry["con"] = con
        return self._con

    def run_sql(self, query: str) -> str:
        from app.services.sql_tool import SQL_QUERY_TIMEOUT, _QueryTimeoutError, _execute_with_timeout, _result_shape
        sql = str(query).strip().rstrip(";").strip()
        refused = ("REFUSED - run_sql runs ONE read-only SELECT (or WITH ... SELECT) statement; "
                   "nothing that writes, loads, attaches or changes settings.")
        if not _STARTS.match(re.sub(r"^(\s|--[^\n]*(\n|$)|/\*.*?\*/)+", "", sql, flags=re.S)):
            return refused
        con = self._connection().cursor()
        try:
            if not _one_select(con, sql):
                return refused
            result = _execute_with_timeout(con, sql, timeout=self.sql_timeout or SQL_QUERY_TIMEOUT)
            col_names = [d[0] for d in (con.description or [])]
        except _QueryTimeoutError as e:
            return f"SQL ERROR - {e} (timeout). Narrow the query."
        except Exception as e:  # noqa: BLE001 - the error text is what the model repairs from
            return f"SQL ERROR - {type(e).__name__}: {e}{self._repair_hint(sql, str(e))}"
        finally:
            con.close()
        n, shown = len(result), min(len(result), SQL_ROW_CAP)
        texts, said = _rows_as_text(col_names, result[:shown])
        body = "\n".join([" | ".join(col_names)] + texts)
        if len(body) > SQL_OUT_CAP:
            body = body[:SQL_OUT_CAP] + "\n…(output cut here: rows are missing; ask for fewer rows or columns)"
        lines = [body] + ([said] if said else [])
        lines.append(f"(shown {shown} of {n} rows)" if n > shown else f"({n} rows)")
        shape = _result_shape(col_names, result, shown)
        if shape:
            lines.append(shape)
        return "\n".join(lines)

    def _repair_hint(self, sql: str, error: str) -> str:
        """What the database's own message leaves out: the real columns, or the usual slip."""
        if re.search(r"not found in FROM clause|does not have a column named|No matching columns found", error):
            named = [t for t in self.tables if re.search(rf"\b{re.escape(t['table_name'])}\b", sql, re.I)]
            lists = []
            for t in named:
                cols = ", ".join(t["columns"])
                if len(cols) > HINT_COLUMNS_CAP:
                    cols = cols[:HINT_COLUMNS_CAP].rsplit(", ", 1)[0] + ", … (describe_table shows them all)"
                lists.append(f"{t['table_name']}: {cols}")
            text = "\n".join(lists)
            if len(text) > HINT_CAP:
                text = text[:HINT_CAP].rsplit("\n", 1)[0] + "\n… (more tables: use describe_table)"
            return f"\nColumns of the tables named:\n{text}" if text else ""
        near = re.search(r'syntax error at or near "(\w+)"', error)
        if near and near.group(1).upper() not in _CLAUSES and re.search(
                rf"""[\w)"']\s+{near.group(1)}\s*(,|\)|\bFROM\b|$)""", sql, re.I):
            return f'\n"{near.group(1)}" is a keyword here: write AS before a column\'s new name.'
        if "Conversion Error" in error:
            return "\nSome cells are empty or hold other text: use TRY_CAST(... AS type), which gives NULL for those."
        return ""

    # -- tables -------------------------------------------------------------
    def _find_table(self, name: str):
        want = name.strip().strip('"').lower()
        return next((t for t in self.tables if t["table_name"].lower() == want), None)

    def describe_table(self, name: str) -> str:
        names = [n.strip() for n in str(name).split(",") if n.strip()]
        over, names = names[DESCRIBE_MAX_TABLES:], names[:DESCRIBE_MAX_TABLES]
        if len(names) <= DESCRIBE_FULL:
            return "\n\n".join(self._describe_one(n) for n in names) or "ERROR - no table name given."
        cap = DESCRIBE_MANY_CAP // len(names) - 40
        out = [self._describe_short(n, cap) for n in names]
        if over:
            out.append(f"({DESCRIBE_MAX_TABLES} tables at most in one call; not described: {', '.join(over)})"[:400])
        return "\n\n".join(out)[:DESCRIBE_MANY_CAP]

    def _describe_short(self, name: str, cap: int) -> str:
        """What one of many tables holds, its columns and types, and its notes as far as they fit."""
        from app.services.sql_tool import _infer_column_types
        t = self._find_table(name)
        if t is None:
            return self._describe_one(name)
        card = next((c for c in self.cards if c.get("table") == t["table_name"]), {})
        rows = t.get("rows") or []
        types_ = _infer_column_types(t["columns"], rows)
        out = [f"TABLE {t['table_name']} - {t.get('row_count', len(rows))} rows"]
        if card.get("holds"):
            out.append(f"Holds: {_one_line(card['holds'], 300)}")
        printed = _printed_columns(t["columns"], rows, types_)

        def column(c):
            if c in printed:
                return f"{c} (number; {printed[c][1]} text cells are NULL here, see {printed[c][0]})"
            return c + (" (number)" if types_[c] == "DOUBLE" else "")

        out.append("Columns: " + ", ".join(map(column, t["columns"])))
        text = "\n".join(out)
        for caveat in card.get("caveats") or []:
            room = cap - len(text) - 7
            if room < 60:
                break
            text += "\nNote: " + _one_line(caveat, room)
        return text if len(text) <= cap else text[:cap - 7] + "\n…(cut)"

    def _describe_one(self, name: str) -> str:
        from app.services.sql_tool import _infer_column_types, _table_schema_body
        t = self._find_table(name)
        if t is None:
            all_names = [x["table_name"] for x in self.tables]
            close = [n for n in all_names if name.lower() in n.lower()]
            close += [n for n in difflib.get_close_matches(name, all_names, n=5, cutoff=0.5) if n not in close]
            return f"UNKNOWN TABLE {name!r}. Close names: {', '.join(close[:8]) or 'none - see the index'}."
        card = next((c for c in self.cards if c.get("table") == t["table_name"]), {})
        rows = t.get("rows") or []
        out = [f"TABLE {t['table_name']} - {t.get('row_count', len(rows))} rows"]
        for label, key in (("Holds", "holds"), ("One row is", "one_row_is"),
                           ("Identifier column", "identifier_column")):
            if card.get(key):
                out.append(f"{label}: {card[key]}")
        for caveat in card.get("caveats") or []:
            out.append(f"Note: {caveat}")
        for join in card.get("declared_joins") or []:
            out.append(f"Join: {json.dumps(join, ensure_ascii=False)}")
        types_ = _infer_column_types(t["columns"], rows)
        body = _table_schema_body(t["columns"], rows, types_).rstrip()
        for c, (printed, n) in _printed_columns(t["columns"], rows, types_).items():
            note = f"numeric; {n} cell{'' if n == 1 else 's'} hold text and are NULL here - {printed} has every cell as printed"
            body = body.replace(f"  {c} (numeric)", f"  {c} ({note})", 1) if f"  {c} (numeric)" in body \
                else body + f"\n  {c} ({note})"
        out.append(body)
        text = "\n".join(out)
        return text if len(text) <= DESCRIBE_CAP else text[:DESCRIBE_CAP] + "\n…(cut)"

    # -- documents ----------------------------------------------------------
    def _documents_by_id(self, ids) -> dict:
        """{id: document} for these ids. A document shared with everyone is not in the user's own list,
        so it is looked up."""
        known = {d["id"]: d for d in self.documents if d.get("id") in ids}
        missing = [i for i in ids if i is not None and i not in known]
        if missing and self.sb is not None:
            for d in (self.sb.table("documents").select("id, file_name, folder_path, building")
                      .in_("id", missing).execute().data) or []:
                known[d["id"]] = d
        return known

    def _file_names(self, hits: list) -> list:
        docs = self._documents_by_id({h.get("document_id") for h in hits if not h.get("file_name")})
        return [h.get("file_name") or (docs.get(h.get("document_id")) or {}).get("file_name") or "Unknown" for h in hits]

    def search_docs(self, query: str, per_folder: bool = False) -> str:
        from app.services import agent_search
        query, focus = str(query), agent_search.focus_excerpt
        if str(per_folder).strip().lower() in ("true", "1", "yes"):
            return self._search_every_folder(query)
        ticked = list(dict.fromkeys(self.buildings or []))
        if len(ticked) < 2:
            if self._retrieve is not None:
                # The building set goes only when there is one, so a retrieve without the parameter still works.
                narrow = {} if self.buildings is None else {"buildings": self.buildings}
                hits = self._retrieve(query=query, user_id=self.user_id, supabase_client=self.sb, top_k=DOC_TOP_K,
                                      **narrow)
            elif self.buildings is not None and not ticked:
                hits = []  # an empty set holds nothing; None would search every building
            else:
                b = ticked[0] if ticked else None
                hits = agent_search.search_buildings(query, self.user_id, self.sb, [b], DOC_TOP_K)[b]
            if not hits:
                return "No excerpts found for that query."
            return "\n\n".join(f"[{i}] {name}\n{focus(query, h.get('content'), EXCERPT_CAP)}"
                               for i, (name, h) in enumerate(zip(self._file_names(hits), hits), 1))
        # Two or more buildings: the search's one LIMIT would let the larger building crowd the other
        # out, so each building is searched on its own and the lists are taken in turn - each keeps
        # its share, and a building with fewer hits leaves its slots to the others.
        found = (self._search_buildings or agent_search.search_buildings)(query, self.user_id, self.sb, ticked, DOC_TOP_K)
        building_of_doc = {d.get("id"): d.get("building") for d in self.documents}
        merged = []
        for rank in range(max((len(x) for x in found.values()), default=0)):
            for b in ticked:
                if rank < len(found[b]) and len(merged) < DOC_TOP_K:
                    h = found[b][rank]
                    merged.append((building_of_doc.get(h.get("document_id")) or b, h))
        if not merged:
            return "No excerpts found for that query."
        names = self._file_names([h for _, h in merged])
        return "\n\n".join(f"[{i}] {name} (building: {self.building_names.get(b) or b})\n"
                           f"{focus(query, h.get('content'), EXCERPT_CAP)}"
                           for i, (name, (b, h)) in enumerate(zip(names, merged), 1))

    def _search_every_folder(self, query: str) -> str:
        """The best excerpt from every folder, best folder first - one look-up for a question whose
        answer is spread over many manuals. Folders left out are named, so nothing is missing in silence."""
        from app.services import agent_search
        several = len(set(self.buildings or [])) >= 2

        def label(key):
            building, folder = key
            return folder + (f" (building: {self.building_names.get(building) or building})" if several else "")

        def folder(d):
            return d.get("building"), d.get("folder_path") or "/"

        def named(keys):
            """The folders' names, as many as fit, and how many more there are."""
            out, left = [], SWEEP_NAMES_CAP
            for k in keys:
                left -= len(label(k)) + 2
                if left < 0:
                    return ", ".join(out) + f", and {len(keys) - len(out)} more"
                out.append(label(k))
            return ", ".join(out)

        found = agent_search.search_folders(
            query, self.user_id, self.sb, lambda ids: {i: folder(d) for i, d in self._documents_by_id(ids).items()},
            None if self.buildings is None else list(dict.fromkeys(self.buildings)))
        shown, rest = found[:SWEEP_FOLDERS], [k for k, _ in found[SWEEP_FOLDERS:]]
        missing = sorted({folder(d) for d in self.documents} - {k for k, _ in found}, key=str)
        tail = []
        if rest:
            tail.append(f"(weaker matches, not shown: {named(rest)})")
        if missing:
            tail.append(f"(no match found in: {named(missing)})")
        if not shown:
            return "No excerpts found for that query."
        heads = [f"[{i}] {key[1].rstrip('/')}/{name}"
                 + (f" (building: {self.building_names.get(key[0]) or key[0]})" if several else "")
                 for i, (name, (key, _)) in enumerate(zip(self._file_names([h for _, h in shown]), shown), 1)]
        room = SWEEP_OUT_CAP - sum(len(x) + 3 for x in heads) - sum(len(x) + 2 for x in tail)
        strong = (len(shown) + 1) // 2
        share = room // (2 * strong + len(shown) - strong)
        caps = [min(SWEEP_EXCERPT_CAP, 2 * share)] * strong + [min(SWEEP_EXCERPT_CAP, share)] * (len(shown) - strong)
        return "\n\n".join([f"{head}\n{agent_search.focus_excerpt(query, h.get('content'), cap)}"
                            for head, (_, h), cap in zip(heads, shown, caps)] + tail)

    def _resolve_document(self, name: str):
        q = str(name).strip()
        folder, _, fname = q.rpartition("/")
        exact = [d for d in self.documents if d["file_name"].lower() == fname.lower()
                 and (not folder or (d.get("folder_path") or "/").lower() == folder.lower())]
        if len(exact) == 1:
            return exact[0], []
        partial = exact or [d for d in self.documents if fname.lower() in d["file_name"].lower()]
        if len(partial) == 1:
            return partial[0], []
        if not partial:
            names = [d["file_name"] for d in self.documents]
            partial = [d for d in self.documents
                       if d["file_name"] in difflib.get_close_matches(fname, names, n=5, cutoff=0.4)]
        return None, partial

    def read_document(self, name: str, offset: int = 1) -> str:
        doc, candidates = self._resolve_document(name)
        if doc is None:
            listed = ", ".join(f"{d.get('folder_path') or '/'}/{d['file_name']}" for d in candidates[:10])
            return f"UNKNOWN DOCUMENT {name!r}. Candidates: {listed or 'none - see the index'}."
        from app.services.exploration_tools.schemas import ReadDocumentArgs
        reader = self._reader
        if reader is None:
            from app.services.exploration_tools.read_document import read_document as reader
        offset = max(1, int(offset or 1))
        res = reader(ReadDocumentArgs(document_id=doc["id"], offset=offset, limit=READ_LINES),
                     self.user_id, self.sb)
        if res.get("error"):
            return f"READ ERROR - {res.get('message')}"
        if res.get("status") == "pending_reindex":
            return f"{doc['file_name']} has no readable text yet."
        start, end, total = res.get("start_line"), res.get("end_line"), res.get("total_lines")
        text = f"{res.get('file_name')} - lines {start}-{end} of {total}\n{res.get('content') or ''}"
        if end is not None and total is not None and end < total:
            text += f"\n(More: call read_document again with offset={end + 1}.)"
        return text


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------
@dataclass
class ToolCall:
    id: Optional[str]
    name: str
    args: dict


@dataclass
class Turn:
    text: str
    tool_calls: list = field(default_factory=list)
    usage: Optional[dict] = None
    cut_off: bool = False  # the model hit its output limit, so `text` stops mid-way


_USAGE = []
_LAST_RUN = {}


def reset_usage():
    _USAGE.clear()


def usage_log() -> list:
    """Every model call's usage since the last reset - read by a measurement run's spend cap."""
    return list(_USAGE)


def last_run() -> dict:
    return dict(_LAST_RUN)


_LAST_CALL_NOTE = "\n\n[That was your last tool call. Answer now from what you have.]"
_NOT_RUN = "NOT RUN - the tool budget is used up. Answer now from what you have."
_CUT_OFF = "\n\n*(This answer was cut off at the length limit. Ask for a narrower part to see the rest.)*"
_NO_ANSWER = "I could not finish an answer within the tool budget."


_ROWS_LINE = re.compile(r"\((?:shown \d+ of )?(\d+) rows\)")
_FAILED = ("ERROR", "SQL ERROR", "REFUSED", "READ ERROR", "UNKNOWN")


def _done_detail(name: str, text: str) -> str:
    """One short line for the chat screen once a tool has finished."""
    text = text or ""
    if text.startswith(_FAILED):
        return "Error: " + _one_line(text, 120)
    if name == "run_sql":
        m = _ROWS_LINE.search(text)
        return f"{m.group(1)} rows" if m else "Done"
    if name == "search_docs":
        n = len(re.findall(r"^\[\d+\] ", text, re.M))
        return f"{n} excerpt" + ("" if n == 1 else "s")
    if name == "read_document":
        return _one_line(text.splitlines()[0] if text else "", 120) or "Done"
    return "Done"


def _run_tools(ctx: AgentContext, calls: list, on_done=None) -> list:
    """Run one turn's tool calls at the same time; results come back in the call order. Each task runs
    in a copy of the caller's context, so tracing still nests under the question."""
    def one(tc):
        text = ctx.call_tool(tc.name, tc.args)
        if on_done:
            on_done((tc.name, _done_detail(tc.name, text)))
        return text

    if len(calls) <= 1:
        return [one(tc) for tc in calls]
    contexts = [contextvars.copy_context() for _ in calls]
    with ThreadPoolExecutor(max_workers=min(TOOL_WORKERS, len(calls))) as pool:
        return list(pool.map(lambda pair: pair[0].run(one, pair[1]), zip(contexts, calls)))


def run_agent(messages, ctx: AgentContext, adapter, max_steps: int = DEFAULT_MAX_STEPS,
              time_budget: float = DEFAULT_TIME_BUDGET_S, clock=time.monotonic, on_event=None,
              on_done=None, on_text=None) -> dict:
    """on_event((tool, args)) as each tool starts, on_done((tool, detail)) as it finishes, and
    on_text(piece) for answer text as the model writes it - when the adapter can stream."""
    building_of, building_names = ctx.building_labels()
    adapter.start(system_prompt(build_index(ctx.cards, ctx.tables, ctx.documents, building_of=building_of,
                                            buildings=building_names),
                                max_steps, building_names), messages)
    streams = on_text is not None and "on_text" in inspect.signature(adapter.step).parameters
    steps, stopped, t0, streamed = [], None, clock(), False
    while True:
        allow = len(steps) < max_steps and clock() - t0 < time_budget
        if not allow and stopped is None:
            stopped = "step_cap" if len(steps) >= max_steps else "time_budget"
        spoken = []
        if streams:
            def speak(piece, _spoken=spoken):
                _spoken.append(piece)
                on_text(piece)
            turn = adapter.step(allow_tools=allow, on_text=speak)
        else:
            turn = adapter.step(allow_tools=allow)
        if turn.usage:
            _USAGE.append(turn.usage)
        if not allow or not turn.tool_calls:
            answer = turn.text if (turn.text or "").strip() else _NO_ANSWER
            streamed = bool(spoken) and answer == turn.text
            if turn.cut_off and answer == turn.text:
                answer += _CUT_OFF
                if streamed:
                    on_text(_CUT_OFF)
            break
        if spoken:
            on_text("\n\n")  # text written before a tool call stays apart from what follows
        slots, todo = [None] * len(turn.tool_calls), []
        for i, tc in enumerate(turn.tool_calls):
            if len(steps) + len(todo) >= max_steps:
                slots[i] = (tc.id, tc.name, _NOT_RUN)
            else:
                todo.append((i, tc))
        if on_event:
            for _, tc in todo:
                on_event((tc.name, tc.args))
        texts = _run_tools(ctx, [tc for _, tc in todo], on_done)
        for (i, tc), text in zip(todo, texts):
            steps.append({"tool": tc.name, "args": tc.args, "chars": len(text)})
            if len(steps) == max_steps:
                text += _LAST_CALL_NOTE
            slots[i] = (tc.id, tc.name, text)
        adapter.add_tool_results(slots)
    return {"answer": answer, "steps": steps, "stopped": stopped, "seconds": round(clock() - t0, 1),
            "streamed": streamed}


_END = object()


def stream_agent(messages, user_id, supabase_client, adapter=None, buildings=None):
    """stream_response's agent-mode path: the same event names the chat route and the eval read.
    `buildings` is the chat's ticked building ids: the agent loads, searches, reads and indexes only
    those (None narrows nothing).
    The loop runs on a worker thread, so each tool's start and finish and the answer's text go out
    while the model is still working; an error in the loop is raised here, as before."""
    if buildings is None:  # the two-argument call, exactly as before buildings existed
        ctx = AgentContext.from_database(user_id, supabase_client)
    else:
        ctx = AgentContext.from_database(user_id, supabase_client, buildings=buildings)
    try:
        ctx.prefetch()
        adapter = adapter or adapter_from_env()
    except BaseException:
        ctx.release()
        raise
    events, box = queue.Queue(), {}

    def on_start(ev):
        events.put(("tool_start", json.dumps({"tool": ev[0], "args": ev[1]}, ensure_ascii=False)))

    def on_done(ev):
        events.put(("tool_done", json.dumps({"tool": ev[0], "detail": ev[1]}, ensure_ascii=False)))

    def work():
        try:
            box["result"] = run_agent(
                messages, ctx, adapter,
                max_steps=int(os.environ.get("AGENT_MAX_STEPS", DEFAULT_MAX_STEPS)),
                time_budget=float(os.environ.get("AGENT_TIME_BUDGET_S", DEFAULT_TIME_BUDGET_S)),
                on_event=on_start, on_done=on_done, on_text=lambda piece: events.put(("token", piece)))
        except BaseException as e:  # noqa: BLE001 - handed to the caller below
            box["error"] = e
        finally:
            ctx.release()  # here, not in the generator: the loop may outlive a closed stream
            events.put(_END)

    threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True, name="agent-mode").start()
    while True:
        item = events.get()
        if item is _END:
            break
        yield item
    if "error" in box:
        raise box["error"]
    result = box["result"]
    _LAST_RUN.clear()
    _LAST_RUN.update({k: result[k] for k in ("steps", "stopped", "seconds")})
    logger.info("agent mode: %d tool calls, stopped=%s, %.1fs", len(result["steps"]), result["stopped"],
                result["seconds"])
    if not result.get("streamed"):
        yield ("token", result["answer"])
    yield ("done", "")


# ---------------------------------------------------------------------------
# Model adapters
# ---------------------------------------------------------------------------
def _http_post(url, headers, body):
    import httpx
    r = httpx.post(url, headers=headers, json=body, timeout=180)
    try:
        return r.json()
    except ValueError:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}") from None


class OpenRouterAdapter:
    """OpenAI-compatible chat completions on OpenRouter, with the provider rule on every request."""

    def __init__(self, model, api_key, post=None, base_url=OPENROUTER_URL, provider=None):
        self.model, self.api_key, self.base_url = model, api_key, base_url
        self.post = post or _http_post
        self.provider = provider or dict(OPENROUTER_PROVIDER)
        self.messages = []

    def start(self, system, messages):
        self.messages = [{"role": "system", "content": system}] + [
            {"role": "user" if m["role"] == "user" else "assistant", "content": m["content"]} for m in messages]

    def step(self, allow_tools):
        body = {"model": self.model, "messages": self.messages,
                "tools": [{"type": "function", "function": t} for t in TOOLS],
                "tool_choice": "auto" if allow_tools else "none",
                "provider": self.provider, "usage": {"include": True}}
        resp = self.post(f"{self.base_url}/chat/completions",
                         {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}, body)
        if resp.get("error") or not resp.get("choices"):
            err = resp.get("error") or {}
            raise RuntimeError(f"OpenRouter error: {err.get('message') if isinstance(err, dict) else err}")
        msg = resp["choices"][0].get("message") or {}
        replay = {"role": "assistant", "content": msg.get("content") or ""}
        for key in ("tool_calls", "reasoning_details"):
            if msg.get(key):
                replay[key] = msg[key]
        self.messages.append(replay)
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            calls.append(ToolCall(tc.get("id"), fn.get("name"), args if isinstance(args, dict) else {}))
        u = resp.get("usage") or {}
        usage = {"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0),
                 "cached": (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                 "cost": u.get("cost"), "provider": resp.get("provider")}
        return Turn(text=msg.get("content") or "", tool_calls=calls, usage=usage)

    def add_tool_results(self, results):
        for call_id, _name, text in results:
            self.messages.append({"role": "tool", "tool_call_id": call_id, "content": text})


class GeminiAdapter:
    """google-genai with automatic function calling OFF, so the loop above owns every step."""

    def __init__(self, model, client, service_tier=None):
        self.model, self.client, self.service_tier = model, client, service_tier
        self.system, self.contents = "", []

    def start(self, system, messages):
        from google.genai import types
        self.system = system
        self.contents = [types.Content(role="user" if m["role"] == "user" else "model",
                                       parts=[types.Part(text=m["content"])]) for m in messages]

    def step(self, allow_tools):
        from google.genai import types
        from app.services.llm_config import apply_llm_seed
        config = apply_llm_seed(types.GenerateContentConfig(
            system_instruction=self.system,
            tools=[types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t["name"], description=t["description"],
                                          parameters_json_schema=t["parameters"]) for t in TOOLS])],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(
                mode="AUTO" if allow_tools else "NONE")),
            **({"service_tier": self.service_tier} if self.service_tier else {})))
        resp = self.client.models.generate_content(model=self.model, contents=self.contents, config=config)
        if resp.candidates and resp.candidates[0].content:
            self.contents.append(resp.candidates[0].content)  # keeps thought signatures intact
        return self.parse(resp)

    @staticmethod
    def parse(resp) -> Turn:
        um = getattr(resp, "usage_metadata", None)
        usage = {"input": getattr(um, "prompt_token_count", 0) or 0,
                 "output": (getattr(um, "candidates_token_count", 0) or 0) + (getattr(um, "thoughts_token_count", 0) or 0),
                 "cached": getattr(um, "cached_content_token_count", 0) or 0}
        cands = getattr(resp, "candidates", None) or []
        parts = (getattr(cands[0].content, "parts", None) or []) if cands and cands[0].content else []
        text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", None))
        calls = [ToolCall(getattr(p.function_call, "id", None), p.function_call.name, dict(p.function_call.args or {}))
                 for p in parts if getattr(p, "function_call", None)]
        return Turn(text=text, tool_calls=calls, usage=usage)

    def add_tool_results(self, results):
        from google.genai import types
        self.contents.append(types.Content(role="user", parts=[
            types.Part(function_response=types.FunctionResponse(id=call_id, name=name, response={"result": text}))
            for call_id, name, text in results]))


def _replayable(block):
    """A streamed content block as a plain request block. The stream's final message is the SDK's
    parsed form, which carries fields the API does not accept back; thinking keeps its signature."""
    if isinstance(block, dict):
        return block
    d = block.model_dump(mode="json", exclude_none=True)
    d.pop("parsed_output", None)
    return d


class AnthropicAdapter:
    """Claude's Messages API. The system prompt and the growing conversation are cached; each assistant
    turn is replayed exactly as returned, so thinking blocks stay valid; tool results go back together
    in one user turn."""

    def __init__(self, model, client, max_tokens=ANTHROPIC_MAX_TOKENS, effort=None):
        if model not in ANTHROPIC_PRICES:
            raise ValueError(f"no known price for Claude model {model!r}: add it to ANTHROPIC_PRICES first")
        if effort is not None and effort not in ANTHROPIC_EFFORTS:
            raise ValueError(f"unknown effort {effort!r}: use one of {', '.join(ANTHROPIC_EFFORTS)}")
        self.model, self.client, self.max_tokens, self.effort = model, client, max_tokens, effort
        self.prices = ANTHROPIC_PRICES[model]
        self.system, self.messages = [], []

    def start(self, system, messages):
        self.system = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        self.messages = [{"role": "user" if m["role"] == "user" else "assistant", "content": m["content"]}
                         for m in messages]

    def step(self, allow_tools, on_text=None):
        """One model call. With on_text, the call streams and each piece of text is handed over as it
        is written; the turn that comes back is the same either way."""
        extra = {"output_config": {"effort": self.effort}} if self.effort else {}
        request = dict(
            model=self.model, max_tokens=self.max_tokens, system=self.system, messages=self.messages,
            tools=[{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                   for t in TOOLS],
            tool_choice={"type": "auto" if allow_tools else "none"},
            cache_control={"type": "ephemeral"}, **extra)
        if on_text is None:
            resp = self.client.messages.create(**request)
            content = list(getattr(resp, "content", None) or [])
            replay = content
        else:
            with self.client.messages.stream(**request) as stream:
                for event in stream:
                    if getattr(event, "type", None) == "text" and getattr(event, "text", ""):
                        on_text(event.text)
                resp = stream.get_final_message()
            content = list(getattr(resp, "content", None) or [])
            replay = [_replayable(b) for b in content]
        self.messages.append({"role": "assistant", "content": replay})
        text = "".join(getattr(b, "text", "") or "" for b in content if getattr(b, "type", None) == "text")
        calls = [ToolCall(b.id, b.name, dict(b.input or {}))
                 for b in content if getattr(b, "type", None) == "tool_use"]
        u = resp.usage
        fresh = getattr(u, "input_tokens", 0) or 0
        read = getattr(u, "cache_read_input_tokens", 0) or 0
        write = getattr(u, "cache_creation_input_tokens", 0) or 0
        out = getattr(u, "output_tokens", 0) or 0
        p_in, p_out, p_read, p_write = self.prices
        cost = (fresh * p_in + out * p_out + read * p_read + write * p_write) / 1e6
        usage = {"input": fresh + read + write, "output": out, "cached": read, "cost": cost, "provider": "anthropic"}
        if getattr(resp, "stop_reason", None) == "refusal":
            logger.warning("agent mode: Claude stopped with a refusal")
        return Turn(text=text, tool_calls=calls, usage=usage,
                    cut_off=getattr(resp, "stop_reason", None) == "max_tokens")

    def add_tool_results(self, results):
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "content": text} for call_id, _name, text in results]})


def adapter_from_env(gemini_client=None, anthropic_client=None):
    spec = os.environ.get("AGENT_MODEL", "").strip() or DEFAULT_AGENT_MODEL
    provider, _, model = spec.partition(":")
    if provider == "openrouter" and model:
        key = os.environ.get("OPENROUTER_API_KEY", "").strip()
        if not key:
            raise ValueError("AGENT_MODEL names openrouter but OPENROUTER_API_KEY is not set")
        override = os.environ.get("AGENT_OPENROUTER_PROVIDER", "").strip()
        return OpenRouterAdapter(model, key, provider=json.loads(override) if override else None)
    if provider == "gemini" and model:
        if gemini_client is None:
            from google import genai
            from app.services.settings import get_llm_api_key
            gemini_client = genai.Client(api_key=get_llm_api_key())
        return GeminiAdapter(model, gemini_client, service_tier=os.environ.get("AGENT_GEMINI_TIER") or None)
    if provider == "anthropic" and model:
        if anthropic_client is None:
            from app.services.llm_provider import _get_anthropic_client
            anthropic_client = _get_anthropic_client()
        return AnthropicAdapter(model, anthropic_client,
                                effort=os.environ.get("AGENT_ANTHROPIC_EFFORT", "").strip() or None)
    raise ValueError(f"AGENT_MODEL must be 'gemini:<id>', 'openrouter:<id>' or 'anthropic:<id>', got {spec!r}")
