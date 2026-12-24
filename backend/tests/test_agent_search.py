"""test_agent_search.py - the agent's document search: what an excerpt shows, one ranking call per
search however many buildings are ticked, one look-up that covers every folder, and the ranker.

Everything here runs offline: a fake Supabase client, a fake embedding, a fake ranker, no keys.
Fixtures are invented (this repository is public).

Run:
    venv/Scripts/python -X utf8 tests/test_agent_search.py
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")
os.environ.pop("RERANK_FALLBACK", None)
os.environ.pop("RERANK_PROVIDER", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import agent_mode as am  # noqa: E402
from app.services import agent_search as search  # noqa: E402
from app.services import ingestion, reranker, settings  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {'' if cond else str(detail)[:400]}")
    if not cond:
        FAILS.append(name)


# ---------------------------------------------------------------------------
print("1. an excerpt shows the part of the passage that matches the query")
FILLER = "\n".join(f"General note {i}: keep the area clean and dry at all times." for i in range(60))
LETTER = f"# Pump maker letter\n{FILLER}\nThe guarantee runs for 18 months from delivery.\n{FILLER}"
x = search.focus_excerpt("guarantee months", LETTER, 1000)
check("the fixture hides the fact past the cap", LETTER.find("18 months") > 1000)
check("the matching line is shown", "The guarantee runs for 18 months from delivery." in x, x)
check("the first line is kept, so the reader knows what it is", x.startswith("# Pump maker letter"), x[:80])
check("the excerpt stays inside the cap", len(x) <= 1000, len(x))
check("a cut is marked", "[…]" in x, x)

TABLE = "tag,kind,ends\n" + "\n".join(f"P-{i:03d},pump,2030-01-01" for i in range(200)) + "\nV-777,valve,2031-05-06"
x = search.focus_excerpt("valve V-777", TABLE, 600)
check("a table excerpt keeps its header row and the matching row",
      x.startswith("tag,kind,ends") and "V-777,valve,2031-05-06" in x, x)
check("a short passage is shown whole", search.focus_excerpt("anything", "One\nline.", 1000) == "One line.")
x = search.focus_excerpt("zzzz", LETTER, 1000)
check("with no match the passage is shown from its start", x.startswith("# Pump maker letter General note 0"), x[:90])
x = search.focus_excerpt("guarantee", "word " * 2000 + "the guarantee is 9 years " + "word " * 2000, 800)
check("one very long line is still searched", "the guarantee is 9 years" in x and len(x) <= 800, len(x))

LONG_TITLE = "a very long opening line " * 20
x = search.focus_excerpt("guarantee months", LETTER.replace("# Pump maker letter", LONG_TITLE), 280)
check("a long first line leaves room for the match in a small excerpt", "guarantee runs for 18 months" in x, x)

check("no room, no excerpt, and never a crash", [search.focus_excerpt("a", t, n) for t in ("", "  ", LETTER) for n in (-20, 0)]
      == [""] * 6)
check("an excerpt never passes its cap, however small",
      all(len(search.focus_excerpt("guarantee months", LETTER, n)) <= n for n in range(1, 700, 7)))
x = search.focus_excerpt("zzz", "long opening " * 25, 200)
check("a cut inside the first line is marked too", x.endswith("[…]") and len(x) <= 200, x)

seen_doc = am.AgentContext("u1", None, [], [], [{"id": "d", "file_name": "letter.md", "folder_path": "/om"}],
                           retrieve=lambda **k: [{"file_name": "letter.md", "content": LETTER.replace(FILLER, FILLER * 2)}])
check("search_docs shows the matching part", "18 months" in seen_doc.search_docs("guarantee months"))

from app.services.ingestion import chunk_document  # noqa: E402

PAGE = " ".join(f"word{i % 997:03d}" for i in range(1400))  # about 7 characters a word, as in a manual
PIECES = chunk_document(PAGE, "manual.md")
whole = am.AgentContext("u1", None, [], [], [{"id": "d", "file_name": "manual.md", "folder_path": "/om"}],
                        retrieve=lambda **k: [{"file_name": "manual.md", "content": p} for p in PIECES])
out = whole.search_docs("word500")
check("a text passage, as the app cuts manuals, is shown whole", len(PIECES) > 1 and all(p in out for p in PIECES)
      and "[…]" not in out, [len(p) for p in PIECES])

# ---------------------------------------------------------------------------
# A live-shaped search: rows per building, an embedding counter and a ranking counter.
DOCS = [{"id": f"{b}{i}", "file_name": f"{b}-{i}.md", "folder_path": f"/{b}-{i}", "building": b}
        for b in ("acme", "zenith") for i in range(5)]
ROWS = {b: [{"id": f"{b}{i}c{j}", "document_id": f"{b}{i}", "content": f"{b} folder {i} passage {j}"}
            for j in range(3) for i in range(5)] for b in ("acme", "zenith")}
calls = {"embed": 0, "rank": [], "rpc": []}


class SB:
    def rpc(self, name, params):
        calls["rpc"].append(params)
        got = [r for b in (params["match_buildings"] or list(ROWS)) for r in ROWS[b]][:params["match_count"]]
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=got))


def fake_embed(text, task_type=None):
    calls["embed"] += 1
    return [0.0] * 4


def score(text):
    """A pointwise score, like a cross-encoder's: it depends on the passage alone."""
    return sum(map(ord, text)) * 7919 % 1000


def fake_rank(query, texts):
    calls["rank"].append(list(texts))
    return sorted(range(len(texts)), key=lambda i: -score(texts[i]))


def reset():
    calls.update(embed=0, rank=[], rpc=[])


def context(buildings, rows_docs=DOCS):
    # As from_database does: a chat with ticked buildings holds only their documents.
    rows_docs = [d for d in rows_docs if buildings is None or d["building"] in buildings]
    return am.AgentContext("u1", SB(), [], [], rows_docs, buildings=buildings,
                           building_names={"acme": "Acme", "zenith": "Zenith"})


saved = (ingestion.embed_text, reranker.rank_order, settings.get_hybrid_search_enabled, settings.get_reranking_enabled)
ingestion.embed_text = fake_embed
reranker.rank_order = fake_rank
settings.get_hybrid_search_enabled = settings.get_reranking_enabled = lambda: True

print("1b. a small request does not let the database drop passages")


class ShortcutSB:
    """As measured on the live database: on a fresh connection a request for few rows is answered through
    the vector index, which finds the nearest passages of everyone and then drops those of other
    buildings; a request for many rows reads them all."""
    asked = []

    def rpc(self, name, params):
        n = params["match_count"]
        self.asked.append(n)
        got = [{"id": f"c{i}", "document_id": "d", "content": f"text {i}"} for i in range(500)]
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=got[:n] if n >= 200 else got[:9]))


from app.services import openai_client  # noqa: E402

rows = openai_client.search_rows("pumps", [0.0] * 4, "u1", ShortcutSB(), 32, buildings=["acme"])
check("a search for 32 passages gets 32", len(rows) == 32, (len(rows), ShortcutSB.asked))
check("... the best 32, in order", [r["id"] for r in rows] == [f"c{i}" for i in range(32)], rows[:3])
settings.get_hybrid_search_enabled = lambda: False
rows = openai_client.search_rows("pumps", [0.0] * 4, "u1", ShortcutSB(), 8, buildings=["acme"])
settings.get_hybrid_search_enabled = lambda: True
check("the meaning-only search too", len(rows) == 8, (len(rows), ShortcutSB.asked))

print("1c. the model reads 12 passages, chosen from 32 per building")
real_rows, ROWS = ROWS, {"acme": [{"id": f"w{i}", "document_id": "acme0", "content": f"wide passage {i}"} for i in range(60)],
                         "zenith": []}
reset()
out = context(["acme"]).search_docs("pumps")
ROWS = real_rows
check("12 are shown", am._done_detail("search_docs", out) == "12 excerpts", am._done_detail("search_docs", out))
check("32 went to the ranker, however many are shown", [len(r) for r in calls["rank"]] == [32], [len(r) for r in calls["rank"]])

print("2. two ticked buildings cost one embedding and one ranking call per search")
reset()
out = context(["acme", "zenith"]).search_docs("pumps")
check("one embedding", calls["embed"] == 1, calls["embed"])
check("one ranking call", len(calls["rank"]) == 1, len(calls["rank"]))
check("each building is still searched on its own",
      {tuple(p["match_buildings"]) for p in calls["rpc"]} == {("acme",), ("zenith",)}, calls["rpc"])
want = []
best = {b: sorted((r["content"] for r in ROWS[b]), key=lambda t: -score(t)) for b in ROWS}
for a, z in zip(best["acme"], best["zenith"]):
    want += [a, z]
got = [line for line in out.splitlines() if " passage " in line]
check("the excerpts are the ones two separate rankings would give", got == want[:am.DOC_TOP_K], (got, want))
check("each excerpt names its building", out.count("(building: Acme)") == 6 and out.count("(building: Zenith)") == 6, out)

twin = {b: [{"id": f"{b}t", "document_id": f"{b}0", "content": "the same standard letter"}] for b in ROWS}
real_rows, ROWS = ROWS, twin
out = context(["acme", "zenith"]).search_docs("letter")
ROWS = real_rows
check("the same text in both buildings is shown for both", "Acme" in out and "Zenith" in out, out)

real_rows, ROWS = ROWS, {"acme": [{"id": f"k{i}", "document_id": f"acme{i}", "content": "copied page"} for i in range(3)],
                         "zenith": []}
out = context(["acme", "zenith"]).search_docs("page")
ROWS = real_rows
check("the same text twice in one building takes one place", out.count("copied page") == 1, out)

reset()
out = context(["acme"]).search_docs("pumps")
got = [line for line in out.splitlines() if " passage " in line]
check("one building: its best passages, named, on one ranking call",
      got == best["acme"][:am.DOC_TOP_K] and out.startswith("[1] acme-") and len(calls["rank"]) == 1, out)
check("no building set: one search over everything", len(context(None).search_docs("pumps")) > 0
      and calls["rpc"][-1]["match_buildings"] is None, calls["rpc"][-1])

reranker.rank_order = lambda q, t: None
out = context(["acme", "zenith"]).search_docs("pumps")
got = [line for line in out.splitlines() if " passage " in line]
check("when ranking fails the search order stands, buildings in turn",
      got[:4] == ["acme folder 0 passage 0", "zenith folder 0 passage 0", "acme folder 1 passage 0",
                  "zenith folder 1 passage 0"], got)
reranker.rank_order = fake_rank

# ---------------------------------------------------------------------------
print("3. per_folder: one look-up covers every folder")
reset()
out = context(["acme", "zenith"]).search_docs("guarantee", per_folder=True)
heads = [line for line in out.splitlines() if line.startswith("[")]
check("one excerpt from each of the ten folders", len(heads) == 10 and len(set(heads)) == 10, heads)
check("each names its folder, document and building", "/acme-3/acme-3.md (building: Acme)" in out, out)
check("one embedding, one ranking call", calls["embed"] == 1 and len(calls["rank"]) == 1, calls)
best3 = max((r["content"] for r in ROWS["acme"] if r["document_id"] == "acme3"), key=score)
check("a folder shows its best-ranked passage", f"(building: Acme)\n{best3}" in out, out)
check("the screen's excerpt count reads it", am._done_detail("search_docs", out) == "10 excerpts",
      am._done_detail("search_docs", out))

out = context(["acme"]).search_docs("guarantee", per_folder=True)
check("one ticked building: only its folders", "/acme-0/" in out and "zenith" not in out.lower(), out)
out = context(None).search_docs("guarantee", per_folder=True)
check("no building set: every folder", "/acme-0/" in out and "/zenith-4/" in out, out)

quiet = DOCS + [{"id": "q", "file_name": "quiet.md", "folder_path": "/acme-quiet", "building": "acme"}]
out = context(["acme"], quiet).search_docs("guarantee", per_folder=True)
check("a folder with nothing found is named, not left out in silence",
      "/acme-quiet" in out.splitlines()[-1] and "/acme-0" not in out.splitlines()[-1], out)

many = [{"id": f"m{i}", "file_name": f"m{i}.md", "folder_path": f"/m-{i:02d}", "building": "acme"} for i in range(70)]
real_rows, ROWS = ROWS, {"acme": [{"id": f"m{i}c", "document_id": f"m{i}", "content": ("text " * 400) + str(i)}
                                  for i in range(70)], "zenith": []}
out = context(["acme"], many).search_docs("text", per_folder=True)
ROWS = real_rows
heads = [line for line in out.splitlines() if line.startswith("[")]
check("at most SWEEP_FOLDERS folders are shown", len(heads) == am.SWEEP_FOLDERS, len(heads))
check("the reply stays inside its cap", len(out) <= am.SWEEP_OUT_CAP, len(out))
sizes = [len(b) for b in out.split("\n\n") if b.startswith("[")]
check("the stronger half gets more room", sizes[0] > 1.5 * sizes[-1], (sizes[0], sizes[-1]))
check("folders found but not shown are named", "not shown" in out and sum(f"/m-{i:02d}" in out for i in range(70)) == 70,
      out[-600:])
reset()
out = context([]).search_docs("text", per_folder=True)
check("an empty building set finds nothing, and does not search every building", out.startswith("No excerpts") and not calls["rpc"],
      (out, calls["rpc"]))
check("... in the search itself too", search.search_folders("x", "u1", SB(), lambda ids: {}, []) == []
      and search.search_buildings("x", "u1", SB(), [], 5) == {} and not calls["rpc"], calls["rpc"])
lots = [{"id": f"x{i}", "file_name": "f.md", "folder_path": f"/a-very-long-folder-name-{i:04d}", "building": "acme"} for i in range(3000)]
out = context(["acme"], DOCS + lots).search_docs("pumps", per_folder=True)
check("thousands of folders: the excerpts keep their room, the rest is counted", len(out) <= am.SWEEP_OUT_CAP
      and "/acme-0/" in out and " more" in out.splitlines()[-1], (len(out), out[-120:]))


class SharedSB(SB):
    """Finds a document shared with everyone, which is not in the user's own list."""
    def rpc(self, name, params):
        got = [{"id": "s1", "document_id": "shared", "content": "shared passage"}]
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=got))

    def table(self, name):
        q = SimpleNamespace(execute=lambda: SimpleNamespace(data=[
            {"id": "shared", "file_name": "standard.md", "folder_path": "/shared", "building": "acme"}]))
        q.select = q.in_ = lambda *a: q
        return q


for per_folder in (False, True):
    one_s = context(["acme"])
    one_s.sb = SharedSB()
    out = one_s.search_docs("pumps", per_folder=per_folder)
    check(f"a shared document is found and named (per_folder={per_folder})", "standard.md" in out and "shared passage" in out, out[:200])

schema = next(t for t in am.TOOLS if t["name"] == "search_docs")["parameters"]
check("the model is offered per_folder, and it is optional",
      schema["properties"]["per_folder"]["type"] == "boolean" and schema["required"] == ["query"], schema)
check("a string 'false' from a model means false",
      "[1] acme" in context(["acme", "zenith"]).search_docs("x", per_folder="false"))

print("3b. a dropped database connection is tried again; a tool failure is logged")
import logging  # noqa: E402

import httpx  # noqa: E402

drops = {"left": 1}


class DroppingSB(SB):
    def rpc(self, name, params):
        def go():
            if drops["left"] > 0:
                drops["left"] -= 1
                raise httpx.RemoteProtocolError("Server disconnected")
            return SB.rpc(self, name, params).execute()
        return SimpleNamespace(execute=go)


one_b = context(["acme"])
one_b.sb = DroppingSB()
search.RETRY_WAIT_S = 0
out = one_b.search_docs("pumps", per_folder=True)
check("one drop does not lose the search", "/acme-0/" in out, out)
drops["left"] = 99
logged = []
handler = logging.Handler()
handler.emit = lambda rec: logged.append(rec.getMessage())
am.logger.addHandler(handler)
out = one_b.call_tool("search_docs", {"query": "pumps", "per_folder": True})
am.logger.removeHandler(handler)
check("a search that keeps failing says so to the model", out.startswith("ERROR - search_docs failed"), out)
check("... and is logged for us", any("search_docs" in m and "Server disconnected" in m for m in logged), logged)
check("it gives up after a few tries", 99 - drops["left"] == search.RETRIES + 1, 99 - drops["left"])

from postgrest.exceptions import APIError  # noqa: E402

asked = []


class SlowSB(SB):
    """The database stops any request for more than `most` rows."""
    most = 200

    def rpc(self, name, params):
        def go():
            asked.append(params["match_count"])
            if params["match_count"] > self.most:
                raise APIError({"message": "canceling statement due to statement timeout", "code": "57014",
                                "hint": None, "details": None})
            return SB.rpc(self, name, params).execute()
        return SimpleNamespace(execute=go)


one_b.sb = SlowSB()
out = one_b.call_tool("search_docs", {"query": "pumps", "per_folder": True})
check("a search the database stops for taking too long is asked again for fewer passages",
      "/acme-0/" in out and asked[0] == search.SWEEP_ROWS and asked[-1] <= 200, (asked, out[:120]))
one_b.sb.most = 199
asked.clear()
hits = search._fetch("pumps", [0.0], "u1", one_b.sb, 32, ["acme"])
check("a normal search: the same again (the database is warm now), then few rows rather than none",
      asked == [200, 200, 32, 32] and len(hits) == 15, (asked, len(hits)))  # 32 twice: every word, then any word
one_b.sb.most = 0
asked.clear()
out = one_b.call_tool("search_docs", {"query": "pumps", "per_folder": True})
check("... and it does not go on for ever", out.startswith("ERROR - search_docs failed") and len(asked) == search.RETRIES + 1,
      (asked, out[:120]))
one_b.sb.rpc = lambda name, params: SimpleNamespace(execute=lambda: (_ for _ in ()).throw(
    APIError({"message": "function does not exist", "code": "42883", "hint": None, "details": None})))
out = one_b.call_tool("search_docs", {"query": "pumps", "per_folder": True})
check("any other database error is not repeated", out.startswith("ERROR - search_docs failed") and "42883" in out, out)

(ingestion.embed_text, reranker.rank_order, settings.get_hybrid_search_enabled, settings.get_reranking_enabled) = saved

# ---------------------------------------------------------------------------
print("4. many tables in one look-up")
T = [{"table_name": f"t_{i:02d}", "columns": ["tag"] + [f"column_{k}" for k in range(30)], "row_count": 2,
      "rows": [{"tag": "A", **{f"column_{k}": "value " * 20 for k in range(30)}}] * 2} for i in range(14)]
C = [{"table": t["table_name"], "holds": f"Guarantees of part {t['table_name']}.", "caveats": ["note " * 300]} for t in T]
cx = am.AgentContext("u1", None, T, C, [])
d = cx.describe_table(",".join(t["table_name"] for t in T[:12]))
check("twelve tables are described in one call", all(f"TABLE t_{i:02d} " in d for i in range(12)), d[:300])
check("each says what it holds and lists every column",
      all(f"Guarantees of part t_{i:02d}." in d for i in range(12)) and d.count("column_29") == 12, d.count("column_29"))
check("the reply stays inside its cap", len(d) <= am.DESCRIBE_MANY_CAP, len(d))
MIX = {"table_name": "t_mix", "columns": ["tag", "amps"], "row_count": 31,
       "rows": [{"tag": f"T{i}", "amps": str(i)} for i in range(30)] + [{"tag": "D", "amps": "100A (set at 63A)"}]}
d = am.AgentContext("u1", None, T + [MIX], C, []).describe_table("t_00,t_01,t_02,t_mix")
check("a number column that hides text names the column that shows it", "amps_as_printed" in d, d[-300:])
three = cx.describe_table("t_00,t_01,t_02")
check("up to three tables keep the full description", three == "\n\n".join(cx.describe_table(f"t_0{i}") for i in range(3)))
d = cx.describe_table(",".join(t["table_name"] for t in T))
check("names past the limit are said, not dropped in silence", "t_12" in d and "t_13" in d and "not described" in d, d[-200:])

print("5. the prompt says how to answer a question spread over many folders")
p = am.system_prompt("IDX", 16)
check("it names per_folder and UNION ALL BY NAME", "per_folder" in p and "UNION ALL BY NAME" in p, p[:1500])

# ---------------------------------------------------------------------------
print("6. the ranker: every passage in order, and what happens when Cohere refuses")
import cohere  # noqa: E402

TEXTS = [f"passage {i}" for i in range(5)]
sent = {}


class FakeCohere:
    error = None

    def __init__(self, **kw):
        pass

    def rerank(self, model, query, documents, top_n):
        sent.update(top_n=top_n, n=len(documents))
        cohere_models.append(model)
        if FakeCohere.error:
            raise FakeCohere.error
        order = [3, 0, 4, 1, 2]
        return SimpleNamespace(results=[SimpleNamespace(index=i, relevance_score=1 - k / 10) for k, i in enumerate(order[:top_n])])


class TooMany(Exception):
    status_code = 429


posts, cohere_models = [], []
os.environ.pop("RERANK_COHERE_MODEL", None)


def fake_post(url, headers, body):
    posts.append((url, headers, body))
    probs = {"p0": 0.10, "p1": 0.95, "p2": 0.40, "p3": 0.99}  # p4 has no answer
    return {"answers": {k: {"type": "noul", "noul": v, "confidence": 0.9} for k, v in probs.items()},
            "usage": {"total_input_tokens": 1234}}


import tempfile  # noqa: E402

usage = Path(tempfile.mkdtemp()) / "usage.db"
os.environ["RERANK_USAGE_FILE"] = str(usage)
os.environ.pop("RERANK_MONTHLY_LIMITS", None)
kept = (cohere.ClientV2, reranker.get_reranking_provider, reranker.get_cohere_api_key, reranker.get_llm_api_key,
        reranker._post_json)
cohere.ClientV2, reranker._post_json = FakeCohere, fake_post
reranker.get_reranking_provider = lambda: "cohere"
reranker.get_cohere_api_key = reranker.get_llm_api_key = lambda: "k"
try:
    check("cohere ranks every passage, not a top few",
          reranker.rank_order("q", TEXTS) == [3, 0, 4, 1, 2] and sent == {"top_n": 5, "n": 5}, sent)
    os.environ["RERANK_COHERE_MODEL"] = " rerank-v5.0-pro "
    reranker.rank_order("q", TEXTS)
    reranker.rerank_chunks_scored("q", TEXTS, 2)
    check("the agent's Cohere model can be chosen; the classic pipeline keeps the one its cut-off scores were measured on",
          cohere_models == ["rerank-v3.5", "rerank-v5.0-pro", "rerank-v3.5"], cohere_models)
    del os.environ["RERANK_COHERE_MODEL"]
    sent.clear()
    FakeCohere.error = TooMany("10 calls a minute")
    check("no fallback set: a refusal means no ranking", reranker.rank_order("q", TEXTS) is None and not posts, posts)
    os.environ["RERANK_FALLBACK"] = "gemini-decision"
    check("with the fallback set, Gemini Decision ranks instead, unanswered passages last",
          reranker.rank_order("which pump", TEXTS) == [3, 1, 2, 0, 4], posts)
    url, headers, body = posts[-1]
    check("it is one request holding every passage and one yes/no question each",
          len(posts) == 1 and url.endswith("/v1beta/decisions") and headers.get("x-goog-api-key") == "k"
          and body["model"] == reranker.DECISION_MODEL and sorted(body["questions"]) == ["p0", "p1", "p2", "p3", "p4"]
          and all(q["type"] == "noul" for q in body["questions"].values())
          and all(t in body["input"] for t in TEXTS) and "which pump" in body["input"], body)
    FakeCohere.error = None
    posts.clear()
    reranker.rank_order("q", TEXTS)
    check("the fallback is not called when Cohere answers", not posts, posts)
    reranker.get_reranking_provider = lambda: "gemini-decision"
    check("Gemini Decision can also be the ranker itself", reranker.rank_order("q", TEXTS)[0] == 3 and len(posts) == 1)
    # A monthly count per ranker, and a limit the owner sets.
    os.environ["RERANK_FALLBACK"] = "gemini-decision"
    reranker.get_reranking_provider = lambda: "cohere"
    usage.unlink(missing_ok=True)
    posts.clear()
    for _ in range(3):
        reranker.rank_order("q", TEXTS)
    month = reranker.ranker_usage()
    check("each ranking call is counted, by ranker", [v["calls"] for k, v in month.items() if k.startswith("cohere")] == [3]
          and not posts, month)
    os.environ["RERANK_MONTHLY_LIMITS"] = "cohere=4, gemini-decision=100"
    reranker.rank_order("q", TEXTS)
    sent.clear()
    check("at its limit a ranker is not called, and the fallback takes over",
          reranker.rank_order("q", TEXTS)[0] == 3 and not sent and len(posts) == 1, (sent, len(posts)))
    month = reranker.ranker_usage()
    check("tokens are counted for the ranker that is paid by the token",
          month["gemini-decision"] == {"calls": 1, "tokens": 1234}, month)
    reranker.get_cohere_api_key = lambda: "another key"
    sent.clear()
    reranker.rank_order("q", TEXTS)
    check("the limit is per key: a new key starts its own count", sent.get("n") == 5, sent)
    check("no key is written to the file", b"another key" not in usage.read_bytes())
    reranker._this_month = lambda: "2099-01"
    reranker.get_cohere_api_key = lambda: "k"
    sent.clear()
    reranker.rank_order("q", TEXTS)
    check("a new month starts from zero", sent.get("n") == 5, sent)
    usage.write_text("not json")
    check("a broken count file never stops a search", reranker.rank_order("q", TEXTS) is not None)

    # Several searches at once: the count is exact and the limit holds.
    from concurrent.futures import ThreadPoolExecutor
    import subprocess
    usage.unlink()
    os.environ["RERANK_MONTHLY_LIMITS"] = "cohere=25"
    os.environ.pop("RERANK_FALLBACK")
    with ThreadPoolExecutor(8) as pool:
        ran = list(pool.map(lambda _: reranker.rank_order("q", TEXTS) is not None, range(40)))
    check("40 searches at once against a limit of 25: 25 ranked, 25 counted",
          sum(ran) == 25 and [v["calls"] for v in reranker.ranker_usage().values()] == [25], (sum(ran), reranker.ranker_usage()))
    os.environ.pop("RERANK_MONTHLY_LIMITS")
    usage.unlink()
    code = ("import sys; sys.path.insert(0, '.'); from app.services import reranker as r; r._this_month = lambda: '2099-02';"
            "[r._finish(r._reserve('gemini-decision') and 'gemini-decision', 10) for _ in range(50)]")
    procs = [subprocess.Popen([sys.executable, "-X", "utf8", "-c", code], cwd=str(Path(__file__).resolve().parents[1]))
             for _ in range(3)]
    [p.wait() for p in procs]
    reranker._this_month = lambda: "2099-02"
    check("three programs counting at once lose nothing", reranker.ranker_usage() == {"gemini-decision": {"calls": 150, "tokens": 1500}},
          reranker.ranker_usage())
    reranker._this_month = lambda: "2099-01"
    FakeCohere.error = TooMany("10 calls a minute")
    reranker.rank_order("q", TEXTS)
    check("a refused call is not counted", all(v["calls"] == 0 for v in reranker.ranker_usage().values()), reranker.ranker_usage())
    FakeCohere.error = None
    os.environ["RERANK_FALLBACK"] = "gemini-decision"
    reranker.get_cohere_api_key = lambda: ""
    posts.clear()
    check("no Cohere key: the fallback ranks", reranker.rank_order("q", TEXTS)[0] == 3 and len(posts) == 1, posts)
    reranker.get_cohere_api_key = lambda: "k"
    real_gemini, reranker._ORDERS["gemini"] = reranker._ORDERS["gemini"], lambda q, c: ([], 0)
    reranker.get_reranking_provider = lambda: "gemini"
    posts.clear()
    check("a ranker that names no passage has failed: the fallback ranks", reranker.rank_order("q", TEXTS)[0] == 3 and len(posts) == 1)
    reranker._ORDERS["gemini"] = real_gemini
    reranker.get_reranking_provider = lambda: "gemini-decision"
    check("the classic search can use Gemini Decision too", reranker.rerank_chunks("q", TEXTS, 2) == ["passage 3", "passage 1"],
          reranker.rerank_chunks("q", TEXTS, 2))
    posts.clear()
    reranker.rank_order("q", ["long text " * 600] * 400)
    check("a very large pile stays inside what the model takes", len(posts[-1][2]["input"]) < 650_000, len(posts[-1][2]["input"]))
    reranker.get_reranking_provider = lambda: "cohere"
    usage.unlink()
    os.environ["RERANK_MONTHLY_LIMITS"] = "cohere=1"
    ranked = [reranker.rerank_chunks("q", TEXTS, 2) for _ in range(2)]
    check("the classic search is counted and limited too: over the limit it keeps the search order",
          ranked == [["passage 3", "passage 0"], ["passage 0", "passage 1"]]
          and [v["calls"] for v in reranker.ranker_usage().values()] == [1], (ranked, reranker.ranker_usage()))
    os.environ["RERANK_MONTHLY_LIMITS"] = "cohere=0, gemini-decision=0"
    check("both at their limit: the search goes on unranked", reranker.rank_order("q", TEXTS) is None)
    os.environ.pop("RERANK_MONTHLY_LIMITS")

    reranker.get_reranking_provider = lambda: "cohere"
    os.environ["RERANK_PROVIDER"] = "gemini-decision"
    posts.clear()
    sent.clear()
    check("RERANK_PROVIDER goes before the provider in the settings",
          reranker.rank_order("q", TEXTS)[0] == 3 and len(posts) == 1 and not sent, (posts, sent))
    os.environ.pop("RERANK_PROVIDER")
    reranker.get_reranking_provider = lambda: "gemini-decision"
    reranker._post_json = lambda *a: (_ for _ in ()).throw(RuntimeError("HTTP 500"))
    os.environ.pop("RERANK_FALLBACK")
    check("every ranker down: None, never an error", reranker.rank_order("q", TEXTS) is None)
finally:
    os.environ.pop("RERANK_FALLBACK", None)
    (cohere.ClientV2, reranker.get_reranking_provider, reranker.get_cohere_api_key, reranker.get_llm_api_key,
     reranker._post_json) = kept

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
