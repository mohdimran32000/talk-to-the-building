"""Re-embed every chunk, after a change of embedding model or of the text sent to it.

Reads chunk text straight from the database (no need to re-read source files) and writes the
embedding column back, each passage embedded exactly as an upload would (title = its file's name).
While it runs, old and new vectors are mixed and searches are unreliable: stop the app first.

Usage:
    cd backend && venv/Scripts/python scripts/reembed_all.py [--user <uuid-prefix>]
    Add --dry-run to see the work without calling the API.
"""
import argparse
import os
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")

from supabase import create_client  # noqa: E402

from app.services.ingestion import EMBEDDING_DIMS, EMBEDDING_MODEL, embed_batch, embedding_title  # noqa: E402

BATCH = 50


def page_all(sb, table, cols, **eq):
    out, start, step = [], 0, 1000
    while True:
        q = sb.table(table).select(cols)
        for k, v in eq.items():
            q = q.eq(k, v)
        rows = q.order("id").range(start, start + step - 1).execute().data or []
        out.extend(rows)
        if len(rows) < step:
            return out
        start += step


def embed_chunks(chunks, file_names):
    """(chunk, vector) for each chunk. A batch holds passages of one file, because they share its title."""
    by_doc = {}
    for c in chunks:
        by_doc.setdefault(c["document_id"], []).append(c)
    for doc, group in by_doc.items():
        for i in range(0, len(group), BATCH):
            batch = group[i:i + BATCH]
            yield from zip(batch, embed_batch([c["content"] for c in batch], title=embedding_title(file_names.get(doc))),
                           strict=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default=None, help="only this user id (or prefix)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])

    chunks = page_all(sb, "document_chunks", "id,user_id,content,document_id")
    if args.user:
        chunks = [c for c in chunks if str(c["user_id"]).startswith(args.user)]

    missing = [c for c in chunks if c.get("content")]
    print(f"chunks to embed : {len(missing)}")
    print(f"target dims     : {EMBEDDING_DIMS}")
    print(f"model           : {EMBEDDING_MODEL}")
    if args.dry_run:
        print("\n--dry-run, nothing sent")
        return 0

    file_names = {d["id"]: d["file_name"] for d in page_all(sb, "documents", "id,file_name")}
    done, t0 = 0, time.time()
    for c, v in embed_chunks(missing, file_names):
        if len(v) != EMBEDDING_DIMS:
            print(f"FAIL: chunk {c['id']} got {len(v)} dims, expected {EMBEDDING_DIMS}")
            return 1
        sb.table("document_chunks").update({"embedding": v}).eq("id", c["id"]).execute()
        done += 1
        if done % BATCH == 0 or done == len(missing):
            print(f"  {done}/{len(missing)}  ({time.time() - t0:.0f}s)")

    still_null = [c for c in page_all(sb, "document_chunks", "id,embedding")
                  if c.get("embedding") is None]
    print(f"\nre-embedded {done} chunk(s) in {time.time() - t0:.0f}s")
    print(f"chunks still without an embedding: {len(still_null)}")
    return 1 if still_null else 0


if __name__ == "__main__":
    sys.exit(main())
