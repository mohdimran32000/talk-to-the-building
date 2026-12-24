"""test_agent_mode_buildings.py — agent mode sees only the buildings ticked for the chat.

A chat carries a set of building ids. Agent mode must load, search, read and index only those
buildings' tables and documents; with one building or none, the index and the prompt it writes are
byte-identical to what it wrote before buildings existed.

Everything here runs offline: a fake Supabase client, a fake retrieve, no network, no keys.
Fixtures are invented (this repository is public): building `acme` with table `acme_pumps`,
building `zenith` with table `zenith_fans`.

Run:
    venv/Scripts/python -X utf8 tests/test_agent_mode_buildings.py
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

# ingestion builds its Gemini client at import time; the check below never calls it.
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import agent_mode as am  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {'' if cond else detail}")
    if not cond:
        FAILS.append(name)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
PUMPS = {"table_name": "acme_pumps", "columns": ["tag", "kw"], "row_count": 2, "building": "acme",
         "rows": [{"tag": "P-01", "kw": "1.5"}, {"tag": "P-02", "kw": "3.0"}]}
FANS = {"table_name": "zenith_fans", "columns": ["tag", "speed"], "row_count": 3, "building": "zenith",
        "rows": [{"tag": f"F-0{i}", "speed": str(100 * i)} for i in range(1, 4)]}
CARDS = [
    {"table": "acme_pumps", "holds": "One row per pump.", "identifier_column": "tag"},
    {"table": "zenith_fans", "holds": "One row per fan.", "identifier_column": "tag"},
]
DOCS = [
    {"id": "a1", "file_name": "acme-manual.md", "folder_path": "/acme-om", "building": "acme"},
    {"id": "a2", "file_name": "acme-manifest.md", "folder_path": "/acme-om", "building": "acme"},
    {"id": "z1", "file_name": "zenith-manual.md", "folder_path": "/zenith-om", "building": "zenith"},
]
BUILDINGS = [{"id": "acme", "name": "Acme"}, {"id": "zenith", "name": "Zenith"}]


class _FakeQuery:
    """Enough of the PostgREST builder: select, eq on user_id, in_ on any column, order."""

    def __init__(self, sb, name):
        self.sb, self.name, self.cols, self.user, self.ins = sb, name, "*", None, {}

    def select(self, cols):
        self.cols = cols
        return self

    def eq(self, col, value):
        if col == "user_id":
            self.user = value
        return self

    def in_(self, col, values):
        self.ins[col] = list(values)
        return self

    def order(self, *a, **k):
        return self

    def execute(self):
        self.sb.calls.append((self.name, self.cols, dict(self.ins)))
        data = [r for r in self.sb.data.get(self.name, [])
                if (self.user is None or r.get("user_id", self.user) == self.user)
                and all(r.get(c) in vals for c, vals in self.ins.items())]
        want = None if self.cols.strip() == "*" else [c.strip() for c in self.cols.split(",")]
        return SimpleNamespace(data=[dict(r) if want is None else {k: r.get(k) for k in want} for r in data])


class _FakeSB:
    def __init__(self, data):
        self.data, self.calls = data, []

    def table(self, name):
        return _FakeQuery(self, name)


def _sd(tables, user="u1"):
    return [dict(t, id=f"id-{t['table_name']}", user_id=user, created_at="2026-12-01T00:00:00") for t in tables]


def fake_sb():
    return _FakeSB({
        "structured_data": _sd([PUMPS, FANS]),
        "documents": [dict(d, user_id="u1") for d in DOCS],
        "table_cards": [{"table_name": c["table"], "card": c, "user_id": "u1"} for c in CARDS],
        "buildings": [dict(b, user_id="u1") for b in BUILDINGS],
    })


def names(ctx):
    return sorted(t["table_name"] for t in ctx.tables)


def rows_reads(sb):
    return sum(1 for name, cols, _ in sb.calls if name == "structured_data" and "rows" in cols)


# _load_table_cards keeps its own per-user cache; start each read from the fake database.
from app.services import sql_tool  # noqa: E402


def fresh():
    am._DATA_CACHE.clear()
    sql_tool._table_cards_cache = None
    return fake_sb()


# ---------------------------------------------------------------------------
print("1. t_one_building_filters: one ticked building loads only its own tables, cards and documents")
sb = fresh()
c = am.AgentContext.from_database("u1", sb, ["acme"])
check("tables: only acme_pumps", names(c) == ["acme_pumps"], names(c))
check("cards: only the loaded table's", [x.get("table") for x in c.cards] == ["acme_pumps"], c.cards)
check("documents: only acme's", sorted(d["file_name"] for d in c.documents) == ["acme-manifest.md", "acme-manual.md"],
      c.documents)
check("the context knows its set", c.buildings == ["acme"], c.buildings)
check("and the building names", c.building_names.get("acme") == "Acme", c.building_names)

print("2. t_none_means_all: buildings=None narrows nothing, as before")
sb = fresh()
c = am.AgentContext.from_database("u1", sb)
check("both tables", names(c) == ["acme_pumps", "zenith_fans"], names(c))
check("both cards", sorted(x.get("table") for x in c.cards) == ["acme_pumps", "zenith_fans"], c.cards)
check("every document", len(c.documents) == 3, c.documents)
check("no building filter was sent", all("building" not in ins for _, _, ins in sb.calls), sb.calls)
check("no set on the context", c.buildings is None, c.buildings)

print("3. t_cache_keyed_by_set: a kept database is per building set")
sb = fresh()
both = am.AgentContext.from_database("u1", sb, ["acme", "zenith"])
one = am.AgentContext.from_database("u1", sb, ["zenith"])
check("two buildings load both tables", names(both) == ["acme_pumps", "zenith_fans"], names(both))
check("the second set holds no acme_pumps", names(one) == ["zenith_fans"], names(one))
check("and its database cannot query it", one.run_sql("SELECT count(*) FROM acme_pumps").startswith("SQL ERROR"),
      one.run_sql("SELECT count(*) FROM acme_pumps"))
again = am.AgentContext.from_database("u1", sb, ["zenith", "acme"])
check("the same set in another order reuses the kept rows (no third read)", rows_reads(sb) == 2, sb.calls)
check("and still holds both tables", names(again) == ["acme_pumps", "zenith_fans"], names(again))

print("4. t_read_other_building_refused: a document of an unticked building cannot be read")
sb = fresh()
z = am.AgentContext.from_database("u1", sb, ["zenith"])
z._reader = lambda args, user_id, sb: {"file_name": "x", "content": "LEAK", "start_line": 1, "end_line": 1,
                                       "total_lines": 1}
out = z.read_document("acme-manual.md")
check("reading acme-manual.md by exact name is refused", out.startswith("UNKNOWN DOCUMENT"), out)
check("and offers no acme document as a candidate", "acme" not in out.split("Candidates:")[-1], out)
check("a zenith document still reads", "LEAK" in z.read_document("zenith-manual.md"))

print("5. t_search_passes_set: search_docs hands the set to the search")
seen = {}


def fake_retrieve(query, user_id, supabase_client, top_k=5, **kw):
    seen.update(kw)
    return [{"file_name": "zenith-manual.md", "content": "fans"}]


z._retrieve = fake_retrieve
z.search_docs("fans")
check("retrieve gets buildings=['zenith']", seen.get("buildings") == ["zenith"], seen)

print("6. t_index_single_identical: one building writes the same index as none")
TABLES = [PUMPS, FANS]
d_one = {"acme_pumps": "Acme", "zenith_fans": "Acme", "/acme-om": "Acme", "/zenith-om": "Acme"}
check("byte-identical", am.build_index(CARDS, TABLES, DOCS) == am.build_index(CARDS, TABLES, DOCS, building_of=d_one))
check("byte-identical with building_of=None",
      am.build_index(CARDS, TABLES, DOCS) == am.build_index(CARDS, TABLES, DOCS, building_of=None))

print("7. t_index_multi_names_building: two buildings name the building on every table line")
d_two = {"acme_pumps": "Acme", "zenith_fans": "Zenith", "/acme-om": "Acme", "/zenith-om": "Zenith"}
idx = am.build_index(CARDS, TABLES, DOCS, building_of=d_two)
table_lines = [l for l in idx.splitlines() if l.startswith("- ")]
check("two table lines", len(table_lines) == 2, idx)
check("acme_pumps ends · building: Acme",
      any(l.startswith("- acme_pumps") and l.endswith(" · building: Acme") for l in table_lines), idx)
check("zenith_fans ends · building: Zenith",
      any(l.startswith("- zenith_fans") and l.endswith(" · building: Zenith") for l in table_lines), idx)
check("documents grouped by building and folder", "DOCUMENTS (building · folder: files):" in idx
      and "Acme · /acme-om: acme-manifest.md, acme-manual.md" in idx
      and "Zenith · /zenith-om: zenith-manual.md" in idx, idx)

print("7b. the context builds the labels from its own data when two buildings are ticked")
sb = fresh()
b2 = am.AgentContext.from_database("u1", sb, ["acme", "zenith"])
of, ticked = b2.building_labels()
check("labels name both buildings", of.get("acme_pumps") == "Acme" and of.get("/zenith-om") == "Zenith"
      and ticked == ["Acme", "Zenith"], (of, ticked))
one_b = am.AgentContext.from_database("u1", sb, ["acme"])
check("one ticked building gives no labels", one_b.building_labels() == (None, None), one_b.building_labels())

print("8. t_prompt_single_identical: one name writes the same prompt as none")
check("byte-identical", am.system_prompt("IDX", 8) == am.system_prompt("IDX", 8, ["Acme"]))
check("byte-identical with None", am.system_prompt("IDX", 8) == am.system_prompt("IDX", 8, None))

print("9. t_prompt_multi_rule: two names change the first line and add rule 5")
RULE5 = ("5. Several buildings: give every count or list per building, naming the building on every figure, "
         "then the total. When a building's records hold a settled or ruled figure for a count (an owner ruling, "
         "or a settled count in its count or reconciliation tables), use that figure and name its source; never "
         "settle a disagreement yourself. Only when no settled figure exists: use the count two or more of its "
         "documents agree on and name the source; with no such majority give each source's figure and a total "
         "for each.")
p = am.system_prompt("IDX", 8, ["Acme", "Zenith"])
check("first line names the buildings", p.splitlines()[0] ==
      "You answer questions about several buildings from their records: data tables and documents. "
      "Buildings in this chat: Acme, Zenith.", p.splitlines()[0])
check("contains Buildings in this chat: Acme, Zenith", "Buildings in this chat: Acme, Zenith" in p)
check("rule 5 verbatim, right after rule 4", RULE5 in p
      and p.index(RULE5) > p.index("4. Say something is not recorded"), p)
single = am.system_prompt("IDX", 8)
check("nothing else changed", p.replace(p.splitlines()[0], single.splitlines()[0]).replace("\n" + RULE5, "") == single)

print("9b. run_agent writes the labelled index and the several-buildings prompt for a two-building context")


class _Adapter:
    def start(self, system, messages):
        self.system = system

    def step(self, allow_tools):
        return am.Turn(text="ok", tool_calls=[])

    def add_tool_results(self, results):
        pass


ad = _Adapter()
am.run_agent([{"role": "user", "content": "q"}], b2, ad, max_steps=8, time_budget=60)
check("the prompt names both buildings and labels the tables",
      "Buildings in this chat: Acme, Zenith" in ad.system and " · building: Zenith" in ad.system, ad.system[:400])
ad1 = _Adapter()
am.run_agent([{"role": "user", "content": "q"}], one_b, ad1, max_steps=8, time_budget=60)
check("a one-building context writes exactly the plain prompt",
      ad1.system == am.system_prompt(am.build_index(one_b.cards, one_b.tables, one_b.documents), 8), ad1.system[:200])

print("9c. stream_agent hands the chat's set to the context")
got = []
real_from_db = am.AgentContext.from_database
am.AgentContext.from_database = classmethod(
    lambda cls, user_id, sb, buildings=None: got.append(buildings) or am.AgentContext("u1", None, [], [], []))
try:
    list(am.stream_agent([{"role": "user", "content": "q"}], "u1", None, adapter=_Adapter(), buildings=["zenith"]))
    list(am.stream_agent([{"role": "user", "content": "q"}], "u1", None, adapter=_Adapter()))
finally:
    am.AgentContext.from_database = real_from_db
check("buildings=['zenith'] reaches from_database; no set stays None", got == [["zenith"], None], got)

print("10. t_retrieve_passes_match_buildings: the search RPCs are given the set")
from app.services import ingestion, openai_client, settings  # noqa: E402

rpc_calls = []


class _RpcSB:
    def rpc(self, name, params):
        rpc_calls.append((name, params))
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))

    def table(self, name):
        return _FakeQuery(_FakeSB({}), name)


saved = (ingestion.embed_text, settings.get_hybrid_search_enabled, settings.get_reranking_enabled)
try:
    ingestion.embed_text = lambda text, task_type=None: [0.0] * 4
    settings.get_reranking_enabled = lambda: False
    for hybrid, rpc_name in ((True, "match_document_chunks_hybrid"), (False, "match_document_chunks_with_filters")):
        rpc_calls.clear()
        settings.get_hybrid_search_enabled = lambda h=hybrid: h
        openai_client.retrieve_chunks("fans", "u1", _RpcSB(), top_k=3, buildings=["zenith"])
        check(f"{rpc_name} gets match_buildings == ['zenith']",
              rpc_calls and all(n == rpc_name and p.get("match_buildings") == ["zenith"] for n, p in rpc_calls),
              rpc_calls)
        rpc_calls.clear()
        openai_client.retrieve_chunks("fans", "u1", _RpcSB(), top_k=3)
        check(f"{rpc_name} without a set sends NULL (no narrowing)",
              rpc_calls and all(p.get("match_buildings") is None for _, p in rpc_calls), rpc_calls)
finally:
    ingestion.embed_text, settings.get_hybrid_search_enabled, settings.get_reranking_enabled = saved

print("11. t_index_ticked_without_data: two ticked buildings label every line even when one has no data")
DOCS_ACME = [d for d in DOCS if d["building"] == "acme"]
sb = _FakeSB({
    "structured_data": _sd([PUMPS]),
    "documents": [dict(d, user_id="u1") for d in DOCS_ACME],
    "table_cards": [{"table_name": "acme_pumps", "card": CARDS[0], "user_id": "u1"}],
    "buildings": [dict(b, user_id="u1") for b in BUILDINGS],
})
am._DATA_CACHE.clear()
sql_tool._table_cards_cache = None
half = am.AgentContext.from_database("u1", sb, ["acme", "zenith"])
of, ticked = half.building_labels()
idx = am.build_index(half.cards, half.tables, half.documents, building_of=of, buildings=ticked)
check("the only table line still ends · building: Acme",
      [l for l in idx.splitlines() if l.startswith("- ")] == [l for l in idx.splitlines() if l.startswith("- ")
                                                              and l.endswith(" · building: Acme")]
      and any(l.startswith("- acme_pumps") for l in idx.splitlines()), idx)
check("the documents are grouped by building", "DOCUMENTS (building · folder: files):" in idx
      and "Acme · /acme-om: acme-manifest.md, acme-manual.md" in idx, idx)
check("one line says the ticked building with no data has none", "Zenith: no tables or documents" in idx
      and "Acme: no tables or documents" not in idx, idx)
ad2 = _Adapter()
am.run_agent([{"role": "user", "content": "q"}], half, ad2, max_steps=8, time_budget=60)
check("run_agent writes that index", "Zenith: no tables or documents" in ad2.system
      and " · building: Acme" in ad2.system and "Buildings in this chat: Acme, Zenith" in ad2.system, ad2.system)
check("one building (no names) is still byte-identical",
      am.build_index(CARDS, TABLES, DOCS, building_of=None, buildings=None) == am.build_index(CARDS, TABLES, DOCS)
      and am.build_index(CARDS, TABLES, DOCS, buildings=["Acme"]) == am.build_index(CARDS, TABLES, DOCS))

print("12. t_cache_bounded: at most 3 slots per user, least recently used goes; expired slots freed on a write")
cache = am._DataCache()


def load(tag):
    return lambda: [{"table_name": tag}]


e1 = cache.entry(("u1", ("a",)), "k", load("a"))
e2 = cache.entry(("u1", ("b",)), "k", load("b"))
e3 = cache.entry(("u1", ("c",)), "k", load("c"))
cache.release(e1), cache.release(e2), cache.release(e3)
for e in (e1, e2, e3):
    e["con"] = am.duckdb.connect(":memory:")
again = cache.entry(("u1", ("a",)), "k", load("x"))  # a hit: a becomes the most recently used
cache.release(again)
check("a hit returns the kept slot", again is e1, again)
other = cache.entry(("u2", ("a",)), "k", load("u2"))  # another user's slots never count against u1
e4 = cache.entry(("u1", ("d",)), "k", load("d"))
cache.release(e4)
slots = sorted(k for k in cache._by_user if k[0] == "u1")
check("a fourth set evicts the least recently used (b), keeping a, c and d",
      slots == [("u1", ("a",)), ("u1", ("c",)), ("u1", ("d",))], slots)
check("another user's slot is untouched", ("u2", ("a",)) in cache._by_user)


def closed(con):
    try:
        con.execute("SELECT 1")
        return False
    except Exception:  # noqa: BLE001 - duckdb: Connection already closed
        return True


check("the evicted slot's database is closed and its reference dropped", closed(e2["con"]) or e2["con"] is None, e2)

# An evicted slot a question still holds (checked out, or its lock taken) is dropped, never closed.
busy = cache.entry(("u3", ("a",)), "k", load("a"))  # checked out: not released
busy["con"] = am.duckdb.connect(":memory:")
locked_e = cache.entry(("u3", ("b",)), "k", load("b"))
cache.release(locked_e)
locked_e["con"] = am.duckdb.connect(":memory:")
locked_e["lock"].acquire()
for tag in ("c", "d", "e"):
    cache.release(cache.entry(("u3", (tag,)), "k", load(tag)))
check("both were evicted", ("u3", ("a",)) not in cache._by_user and ("u3", ("b",)) not in cache._by_user,
      sorted(cache._by_user))
check("a checked-out slot's database stays open", not closed(busy["con"]))
check("a slot whose lock is held stays open", not closed(locked_e["con"]))
locked_e["lock"].release()

# Expiry: a slot older than DATA_CACHE_MAX_AGE_S is freed on the next write, whatever the count.
cache2 = am._DataCache()
old = cache2.entry(("u1", ("a",)), "k", load("a"))
cache2.release(old)
old["con"] = am.duckdb.connect(":memory:")
old["at"] -= am.DATA_CACHE_MAX_AGE_S + 1
cache2.release(cache2.entry(("u1", ("b",)), "k", load("b")))
check("an expired slot is freed on the next write", ("u1", ("a",)) not in cache2._by_user and closed(old["con"]),
      sorted(cache2._by_user))

print("12b. stream_agent hands its slot back when the question ends")
sb = fresh()
list(am.stream_agent([{"role": "user", "content": "q"}], "u1", sb, adapter=_Adapter(), buildings=["acme"]))
slot = am._DATA_CACHE._by_user.get(("u1", ("acme",)))
check("the slot is no longer checked out", slot is not None and slot.get("users") == 0, slot and slot.get("users"))

print("13. t_search_each_building: two ticked buildings are searched one at a time and merged, every hit tagged")
searched = []


def hits_of(b, top_k):
    did = {"acme": "a1", "zenith": "z1"}[b]
    n = {"acme": top_k, "zenith": 2}[b]  # acme alone could fill every slot
    return [{"file_name": f"{b}-doc{i}.md", "content": f"{b} text {i}", "document_id": did} for i in range(n)]


def per_building_retrieve(query, user_id, supabase_client, top_k=5, **kw):
    searched.append(kw.get("buildings"))
    return hits_of((kw.get("buildings") or ["?"])[0], top_k)


def fake_search_buildings(query, user_id, supabase_client, buildings, top_k):
    searched.extend([b] for b in buildings)
    return {b: hits_of(b, top_k) for b in buildings}


both = am.AgentContext.from_database("u1", fresh(), ["acme", "zenith"])
both._search_buildings = fake_search_buildings
out = both.search_docs("fans")
heads = [l for l in out.splitlines() if l.startswith("[")]
check("one search per ticked building, each narrowed to it", sorted(map(tuple, searched)) == [("acme",), ("zenith",)],
      searched)
check(f"at most {am.DOC_TOP_K} hits", len(heads) == am.DOC_TOP_K, heads)
check("the smaller building keeps its share (both zenith hits are shown)",
      sum("zenith-doc" in h for h in heads) == 2, heads)
check("every hit names its building", all(h.endswith("(building: Acme)") or h.endswith("(building: Zenith)")
                                          for h in heads) and any("zenith-doc0.md (building: Zenith)" in h
                                                                  for h in heads), heads)
check("the screen's excerpt count still reads it", am._done_detail("search_docs", out) == f"{am.DOC_TOP_K} excerpts",
      am._done_detail("search_docs", out))
searched.clear()
solo = am.AgentContext.from_database("u1", fresh(), ["acme"])
solo._retrieve = per_building_retrieve
out1 = solo.search_docs("fans")
check("one building: one search, no building tag (unchanged)",
      searched == [["acme"]] and "(building:" not in out1 and out1.startswith("[1] acme-doc0.md\n"), (searched, out1[:80]))

print("14. t_prompt_wider_look: AGENT_WIDER_LOOK=1 adds rule 5 (look wider); off, the prompt is unchanged")
os.environ.pop("AGENT_WIDER_LOOK", None)
off_single = am.system_prompt("IDX", 8)
off_multi = am.system_prompt("IDX", 8, ["Acme", "Zenith"])
check("off: no wider-look rule", "Look wider than the first match" not in off_single + off_multi)
check("off: several-buildings rule is still rule 5", RULE5 in off_multi, off_multi)
os.environ["AGENT_WIDER_LOOK"] = "1"
try:
    on_single = am.system_prompt("IDX", 8)
    on_multi = am.system_prompt("IDX", 8, ["Acme", "Zenith"])
finally:
    os.environ.pop("AGENT_WIDER_LOOK", None)
check("on: rule 5 is the wider-look rule, right after rule 4",
      "\n5. Look wider than the first match." in on_single and "review comments" not in on_single
      and on_single.index("5. Look wider") > on_single.index("4. Say something is not recorded"), on_single)
for words in ("room", "its name", "feeds", "monitors", "sequence of operation", "delivery", "run_sql"):
    check(f"on: rule 5 mentions {words!r}", words in on_single.split("5. Look wider", 1)[1].split("\n\n")[0])
check("on: one building = the off prompt plus rule 5 only",
      on_single.replace(on_single[on_single.index("\n5. Look wider"):on_single.index("\n\nAnswer in plain")], "")
      == off_single, on_single)
check("on, two buildings: the several-buildings rule becomes rule 6, after rule 5",
      RULE5.replace("5. Several", "6. Several", 1) in on_multi
      and on_multi.index("6. Several") > on_multi.index("5. Look wider"), on_multi)

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
