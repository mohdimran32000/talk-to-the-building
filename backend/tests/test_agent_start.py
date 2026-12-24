"""test_agent_start.py - the start of a question: reading the user's tables, and what a failed query says.

The tables were read in ONE request; with many tables that took half of the time the database allows
even when it was warm, and a slow moment ended the question with an error. No network, no database.

    python -X utf8 tests/test_agent_start.py
"""
import os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")

import httpx
from postgrest.exceptions import APIError
from app.services import agent_mode as am, db_read, sql_tool

FAILS = []
def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {'' if cond else str(detail)[:600]}")
    if not cond: FAILS.append(name)

def timeout(): return APIError({"message": "canceling statement due to statement timeout", "code": "57014", "hint": None, "details": None})
def broken(): return APIError({"message": "column does not exist", "code": "42703", "hint": None, "details": None})

class Query:
    def __init__(self, sb, name): self.sb, self.name, self.where, self.cols, self.by = sb, name, {}, "*", None
    def select(self, cols): self.cols = cols; return self
    def eq(self, col, v): self.where[col] = [v]; return self
    def in_(self, col, vals): self.where[col] = list(vals); return self
    def order(self, by, **k): self.by = by; return self
    def execute(self):
        self.sb.calls.append((self.name, self.cols, self.where))
        for i, (name, wants, err) in enumerate(self.sb.fail):
            if name == self.name and wants in self.cols:
                del self.sb.fail[i]
                raise err
        data = [r for r in self.sb.data.get(self.name, []) if all(r.get(c) in v for c, v in self.where.items())]
        data = sorted(data, key=lambda r: r[self.by]) if self.by else data[::-1]
        return SimpleNamespace(data=[r if self.cols == "*" else {c.strip(): r.get(c.strip()) for c in self.cols.split(",")} for r in data])

class SB:
    def __init__(self, tables, fail=()):
        self.calls, self.fail = [], list(fail)
        self.data = {"structured_data": [dict(t, id=f"id-{t['table_name']}", user_id="u1", building="acme", created_at="x") for t in tables],
                     "documents": [{"id": "d1", "file_name": "a.md", "folder_path": "/a", "building": "acme", "user_id": "u1"}],
                     "table_cards": [{"table_name": "t000", "card": {"table": "t000", "holds": "Pumps."}, "user_id": "u1"}],
                     "buildings": [{"id": "acme", "name": "Acme", "user_id": "u1"}]}
    def table(self, name): return Query(self, name)
    def rows_reads(self): return [w for n, c, w in self.calls if n == "structured_data" and "rows" in c.replace("row_count", "")]

def tables(n, rows=2, count=None):
    return [{"table_name": f"t{i:03d}", "columns": ["a"], "rows": [{"a": str(k)} for k in range(rows)], "row_count": count or rows} for i in range(n)]

def start(sb, buildings=("acme",)):
    am._DATA_CACHE.clear(); sql_tool._table_cards_cache = None
    return am.AgentContext.from_database("u1", sb, None if buildings is None else list(buildings))

def raised(f):
    try: f()
    except Exception as e: return e  # noqa: BLE001
    return None

db_read.time.sleep = lambda s: None

print("1. many tables are read in parts")
sb = SB(tables(150)); c = start(sb); asked = sb.rows_reads()
check("no request asks for more than 60 tables", len(asked) >= 3 and all(len(w.get("id", [None] * 999)) <= 60 for w in asked), [len(w.get("id", [])) for w in asked])
check("every table arrives once, in the order of their names", [t["table_name"] for t in c.tables] == [f"t{i:03d}" for i in range(150)], len(c.tables))
check("each part still names the user and the building", all(w.get("user_id") == ["u1"] and w.get("building") == ["acme"] for w in asked), asked[:1])
sb = SB(tables(5, count=2000)); start(sb)
check("no request asks for more than 3,000 rows", len(sb.rows_reads()) == 5, len(sb.rows_reads()))
sb = SB(tables(3, count=9000)); c = start(sb)
check("a table larger than that is still read, on its own", len(sb.rows_reads()) == 3 and len(c.tables) == 3)
sb = SB(tables(3)); start(sb)
check("few small tables stay one request", len(sb.rows_reads()) == 1)
sb = SB([]); c = start(sb)
check("no tables, no request for rows", c.tables == [] and not sb.rows_reads(), sb.rows_reads())

print("2. a slow moment or a dropped connection does not end the question")
for what, name, col in (("the list of tables", "structured_data", "created_at"), ("the rows", "structured_data", "columns"),
                        ("the documents", "documents", "file_name"), ("the building names", "buildings", "name")):
    for kind, err in (("a time-out", timeout()), ("a dropped connection", httpx.RemoteProtocolError("Server disconnected"))):
        sb = SB(tables(3), [(name, col, err)]); e = raised(lambda: start(sb))
        check(f"{what}: {kind} is tried again", e is None and not sb.fail, repr(e))
sb = SB(tables(3), [("table_cards", "card", timeout())]); c = start(sb)
check("the table descriptions: a time-out is tried again, not answered with none", [x["table"] for x in c.cards] == ["t000"], c.cards)
sb = SB(tables(3), [("structured_data", "columns", timeout())] * 9); e = raised(lambda: start(sb))
check("it gives up after three tries", isinstance(e, APIError) and len(sb.rows_reads()) == 3, (repr(e), len(sb.rows_reads())))
sb = SB(tables(3), [("structured_data", "columns", broken())]); e = raised(lambda: start(sb))
check("another database error is not tried again", isinstance(e, APIError) and len(sb.rows_reads()) == 1, (repr(e), len(sb.rows_reads())))

print("3. a failed query says how to repair it")
T = [{"table_name": "acme_pumps", "columns": ["tag", "level", "kw", "served_on"], "row_count": 2, "rows": [{"tag": "P-1", "level": "L1", "kw": "2", "served_on": ""}, {"tag": "P-2", "level": "L2", "kw": "3", "served_on": "2026-01-02"}]},
     {"table_name": "acme_rooms", "columns": ["room_id", "name"], "row_count": 1, "rows": [{"room_id": "R-1", "name": "Plant"}]},
     {"table_name": "acme_wide", "columns": [f"a_rather_long_column_name_{i}" for i in range(400)], "row_count": 1, "rows": [{}]}]
c = am.AgentContext("u1", None, T, [], [])
r = c.run_sql("SELECT warranty FROM acme_pumps")
check("a wrong column: the table's real columns are listed", r.startswith("SQL ERROR") and "acme_pumps: tag, level, kw, served_on" in r, r)
check("tables the query does not name are left out", "acme_rooms:" not in r, r)
r = c.run_sql("SELECT p.tag, q.room_name FROM acme_pumps p JOIN acme_rooms q ON true")
check("two tables: both are listed", "acme_pumps: tag" in r and "acme_rooms: room_id, name" in r, r)
r = c.run_sql("SELECT nope FROM acme_wide")
check("a very wide table is cut, and says so", len(r) < 3_000 and "describe_table" in r, len(r))
r = c.run_sql("SELECT level, count(*) types FROM acme_pumps GROUP BY 1")
check("a new name that is a keyword: write AS before it", r.startswith("SQL ERROR") and "AS before" in r, r)
r = c.run_sql("SELECT level FROM acme_pumps WHERE (")
check("another typing mistake gets no wrong advice", r.startswith("SQL ERROR") and "AS before" not in r and "acme_pumps: tag" not in r, r)
r = c.run_sql("SELECT CAST(served_on AS DATE) FROM acme_pumps")
check("empty cells in a date: use TRY_CAST", r.startswith("SQL ERROR") and "TRY_CAST" in r, r)
r = c.run_sql("SELECT * FROM read_csv('C:/Windows/win.ini')")
check("a refused file read gets no column list", r.startswith("SQL ERROR") and "Columns of" not in r, r)
check("a good query is unchanged", c.run_sql("SELECT tag FROM acme_pumps ORDER BY 1").startswith("tag\nP-1\nP-2"))

print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED: ' + '; '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
