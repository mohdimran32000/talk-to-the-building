"""test_agent_values_shown.py - what a table holds must reach the model, or the model must be told.

  1. text inside a mostly-numeric column is kept beside the number, not turned into a blank
  2. a long note is shown whole when the result is small, and a cut is always announced
  3. an ordinary word such as "load" used as a name is not mistaken for a command
  4. an answer that hit the output limit says so
  5. with agent mode off, a chat limited to some buildings is refused rather than answered from all

Offline: invented data, scripted model, no network, no keys.

Run:
    venv/Scripts/python -X utf8 tests/test_agent_values_shown.py
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import agent_mode as am, openai_client

FAILS = []


def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {'' if cond else detail}")
    if not cond:
        FAILS.append(name)


def ctx(*tables):
    return am.AgentContext(user_id="u1", supabase_client=None, tables=list(tables), cards=[], documents=[])


def table(name, columns, rows):
    return {"table_name": name, "columns": columns, "row_count": len(rows),
            "rows": [dict(zip(columns, r)) for r in rows]}


# ---------------------------------------------------------------------------
print("1. text inside a mostly-numeric column survives")
feeders = table("acme_feeders", ["tag", "breaker_a", "kw"],
                [[f"F-{i}", str(10 * i), str(i)] for i in range(1, 10)] + [["F-10", "100A (Set @ 63A)", "10"]])
c = ctx(feeders)
out = c.run_sql("SELECT * FROM acme_feeders WHERE tag = 'F-10'")
check("SELECT * shows the printed text", "100A (Set @ 63A)" in out, out)
check("the column still adds up as numbers",
      "450" in c.run_sql("SELECT SUM(breaker_a) AS total FROM acme_feeders"),
      c.run_sql("SELECT SUM(breaker_a) AS total FROM acme_feeders"))
out = c.run_sql("SELECT breaker_a_as_printed FROM acme_feeders WHERE tag IN ('F-1', 'F-10') ORDER BY kw")
check("the companion column holds every row as printed, not only the text ones",
      "\n10\n" in out and "100A (Set @ 63A)" in out, out)
d = c.describe_table("acme_feeders")
line = next((x for x in d.splitlines() if x.strip().startswith("breaker_a (")), "")
check("describe_table says how many cells are text and where to read them",
      "1 " in line and "breaker_a_as_printed" in line, d)
check("a column that is all numbers gets no companion", "kw_as_printed" not in d, d)
taken = table("acme_taken", ["amps", "amps_as_printed"],
              [[str(i), f"{i} A"] for i in range(1, 10)] + [["two sets", "2 sets"]])
c = ctx(taken)
out = c.run_sql("SELECT * FROM acme_taken")
check("a table that already has that column name still loads, and loses nothing",
      not out.startswith("SQL ERROR") and "two sets" in out and "2 sets" in out, out)

# ---------------------------------------------------------------------------
print("2. long cells")
note = "n" * 900 + " RULING: use 67"
one = table("acme_notes", ["tag", "note"], [["A-1", note]])
out = ctx(one).run_sql("SELECT * FROM acme_notes")
check("one long note is shown to its end", "RULING: use 67" in out, out[-200:])
many = table("acme_many", ["tag", "note"], [[f"A-{i}", note] for i in range(100)])
out = ctx(many).run_sql("SELECT * FROM acme_many")
check("a hundred long notes are still kept short", len(out) < 40_000 and "RULING" not in out, len(out))
check("every one of the hundred rows is there", all(f"A-{i} |" in out for i in range(100)))
cut = next((x for x in out.splitlines() if "cut at" in x), "")
check("the cut is announced, with the column and how to read the rest",
      "100 " in cut and "note" in cut and "fewer rows" in cut, cut or out[-300:])
short = ctx(table("acme_short", ["v"], [["abc"]])).run_sql("SELECT v FROM acme_short")
check("a result with nothing cut says nothing about cutting", "cut at" not in short, short)

# ---------------------------------------------------------------------------
print("3. ordinary words are not commands")
c = ctx(feeders, table("acme_set", ["tag", "set"], [["V-1", "21.5"]]))
for sql, want in (("SELECT SUM(kw) AS load FROM acme_feeders", "55"),
                  ("SELECT set FROM acme_set", "21.5"),
                  ("SELECT tag -- the call; and the set\nFROM acme_set", "V-1")):
    out = c.run_sql(sql)
    check(f"runs: {sql[:44]!r}", want in out and not out.startswith(("REFUSED", "SQL ERROR")), out)
for sql in ("LOAD httpfs", "CALL pragma_version()", "WITH x AS (SELECT 1) UPDATE acme_set SET tag = 'x'",
            "WITH x AS (SELECT 1) INSERT INTO acme_set SELECT 'x', 'y'", "SELECT 1; SELECT 2",
            "FROM acme_set; DROP TABLE acme_set", "RESET threads", "EXPORT DATABASE 'x'"):
    out = c.run_sql(sql)
    check(f"still refused: {sql[:44]!r}", out.startswith("REFUSED"), out)
check("the table is untouched", "V-1" in c.run_sql("SELECT tag FROM acme_set"))
check("a typing mistake is a SQL ERROR the model can repair, not a refusal",
      c.run_sql("SELECT tag FROM acme_set WHERE (").startswith("SQL ERROR"),
      c.run_sql("SELECT tag FROM acme_set WHERE ("))

# ---------------------------------------------------------------------------
print("4. an answer that hit the output limit says so")


class Scripted:
    def __init__(self, turn):
        self.turn = turn

    def start(self, system, messages):
        pass

    def step(self, allow_tools, on_text=None):
        if on_text:
            on_text(self.turn.text)
        return self.turn


def claude_turn(stop_reason):
    resp = SimpleNamespace(content=[SimpleNamespace(type="text", text="Pump one. Pump tw")], stop_reason=stop_reason,
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1))
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: resp))
    ad = am.AnthropicAdapter("claude-sonnet-5-5", client)
    ad.start("s", [{"role": "user", "content": "q"}])
    return ad.step(allow_tools=True)


for stop, want in (("max_tokens", True), ("end_turn", False)):
    pieces = []
    res = am.run_agent([], ctx(feeders), Scripted(claude_turn(stop)), on_text=pieces.append)
    check(f"{stop}: the answer {'says' if want else 'does not say'} it was cut off",
          ("cut off" in res["answer"]) is want, res["answer"])
    check(f"{stop}: the screen got exactly the stored answer, once",
          res["streamed"] and "".join(pieces) == res["answer"], (pieces, res))

# ---------------------------------------------------------------------------
print("5. agent mode off and the chat names buildings")


class OldPath(Exception):
    pass


def old_path():
    raise OldPath


class Buildings:
    """The one query the check makes: this user's building ids."""

    def __init__(self, ids):
        self.ids = ids

    def table(self, name):
        assert name == "buildings", name
        return self

    def select(self, *_):
        return self

    def eq(self, col, value):
        assert (col, value) == ("user_id", "u1")
        return self

    def execute(self):
        if self.ids is None:
            raise RuntimeError("database down")
        return SimpleNamespace(data=[{"id": i} for i in self.ids])


def ask(owned, ticked):
    try:
        return list(openai_client.stream_response(
            messages=[{"role": "user", "content": "how many pumps?"}], user_id="u1", supabase_client=Buildings(owned),
            has_documents=True, has_structured_data=True, structured_tables=[], buildings=ticked))
    except OldPath:
        return "old path"


real_client = openai_client._get_client
openai_client._get_client = old_path
os.environ["AGENT_MODE"] = "0"
try:
    out = ask(["acme", "zenith"], ["acme"])
    check("one of two buildings ticked: an error event, never an answer from both",
          out != "old path" and [e[0] for e in out] == ["error"], out)
    check("the error says what to do", out != "old path" and "AGENT_MODE" in out[0][1], out)
    check("every building ticked: nothing to narrow, so the classic path answers",
          ask(["acme", "zenith"], ["zenith", "acme"]) == "old path")
    check("a user with one building keeps the off switch", ask(["default"], ["default"]) == "old path")
    check("buildings cannot be read: refused, not guessed", ask(None, ["acme"]) != "old path")
    check("no building set given (old callers): unchanged", ask(["acme", "zenith"], None) == "old path")
finally:
    openai_client._get_client = real_client
    os.environ.pop("AGENT_MODE", None)

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
