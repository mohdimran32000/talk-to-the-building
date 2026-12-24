"""test_embedding_model.py - what is sent to the embedding model, and what is refused back.

A question and a passage must be written the way gemini-embedding-2 expects (it has no task_type
setting: the text itself says what it is), every text must get its own vector, and a passage must be
embedded the same way whether it is uploaded or re-embedded. No network, no database.

    python -X utf8 tests/test_embedding_model.py
"""
import importlib.util, os, sys
from pathlib import Path
BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")
os.environ.pop("RETRIEVAL_CHUNK_IDENTITY", None)

from app.services import ingestion as ing

FAILS = []
def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {'' if cond else detail}")
    if not cond: FAILS.append(name)


class _Vec:
    def __init__(self, tag): self.values = [tag]
class _Response:
    def __init__(self, vecs): self.embeddings = vecs

calls, merge = [], False
def texts_of(contents):
    """The separate texts of a request: only a Content object is a text of its own."""
    items = contents if isinstance(contents, list) else [contents]
    if any(isinstance(c, str) for c in items):  # gemini-embedding-2 joins plain strings into one vector
        return ["".join(str(c) for c in items)]
    return ["".join(p.text for p in c.parts) for c in items]

def fake(func, *args, **kw):
    t = texts_of(kw["contents"])
    calls.append({"model": kw["model"], "config": dict(kw.get("config") or {}), "texts": t})
    return _Response([_Vec(x) for x in (t[:1] if merge and len(t) > 1 else t)])
ing._embed_with_retry = fake
ing.time.sleep = lambda s: None

print("what is sent")
v = ing.embed_text("How many pumps?", ing.TASK_TYPE_QUERY)
check("the model is gemini-embedding-2", calls[-1]["model"].endswith("gemini-embedding-2"), calls[-1]["model"])
check("a question says it is a search question", calls[-1]["texts"] == ["task: search result | query: How many pumps?"], calls[-1])
check("no task_type and no title setting (the model has neither)", set(calls[-1]["config"]) == {"output_dimensionality"}, calls[-1]["config"])
check("vectors stay at 1536 numbers, the width of the column", calls[-1]["config"].get("output_dimensionality") == 1536)
ing.embed_text("How many pumps?", ing.TASK_TYPE_QUERY, title="Pump list")
check("a question never carries a title", "Pump list" not in calls[-1]["texts"][0], calls[-1])
ing.embed_text("Pump 1, roof", title="pump list")
check("a passage carries its title", calls[-1]["texts"] == ["title: pump list | text: Pump 1, roof"], calls[-1])
ing.embed_text("Pump 1, roof")
check("a passage without a title says none", calls[-1]["texts"] == ["title: none | text: Pump 1, roof"], calls[-1])

print("\nseveral passages")
calls.clear()
v = ing.embed_batch(["a", "b", "c"], title="pump list")
check("one vector per passage, in order", [x[0] for x in v] == [f"title: pump list | text: {t}" for t in "abc"], v)
check("sent together, not one by one", len(calls) == 1, len(calls))
calls.clear(); merge = True
v = ing.embed_batch(["a", "b", "c"], title="pump list")
merge = False
check("fewer vectors than passages is not accepted: each is asked again on its own",
      [x[0] for x in v] == [f"title: pump list | text: {t}" for t in "abc"], v)
calls.clear()
ing.embed_batch(["x" * 40_000, "y" * 40_000])
check("long passages do not share one request", len(calls) == 2, len(calls))
check("nothing to embed, nothing sent", ing.embed_batch([]) == [] and len(calls) == 2)

print("\nthe title of a passage")
check("the file name without ending, spaces for underscores", ing.embedding_title("site_pump_list.v2.csv") == "site pump list.v2", ing.embedding_title("site_pump_list.v2.csv"))
check("no file name, no title", ing.embedding_title(None) is None and ing.embedding_title("") is None)
calls.clear()
rows = ing._embed_and_build_chunk_rows(["Pump 1, roof"], "doc-1", "user-1", "site_pump_list.csv", "/pumps")
check("an upload embeds the passage with its file's title", calls[-1]["texts"] == ["title: site pump list | text: Pump 1, roof"], calls[-1])
check("the stored passage itself is unchanged", rows[0]["content"] == "Pump 1, roof", rows[0]["content"])

print("\nre-embedding")
spec = importlib.util.spec_from_file_location("reembed_all", BACKEND / "scripts" / "reembed_all.py")
re_all = importlib.util.module_from_spec(spec); spec.loader.exec_module(re_all)
calls.clear()
chunks = [dict(id="1", document_id="A", content="Pump 1"), dict(id="2", document_id="B", content="Fan 1"), dict(id="3", document_id="A", content="Pump 2")]
got = {c["id"]: v[0] for c, v in re_all.embed_chunks(chunks, {"A": "site_pump_list.csv", "B": "fans.md"})}
check("each passage gets the same text as at upload, whatever its neighbours", got == {
    "1": "title: site pump list | text: Pump 1", "2": "title: fans | text: Fan 1", "3": "title: site pump list | text: Pump 2"}, got)

print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED: ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
