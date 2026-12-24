# Talk to the Building

An agentic RAG assistant for building operations. Upload O&M manuals, electrical load schedules, maintenance contracts, and drawings — then ask questions in plain English and get grounded, cited answers.

> *"What's the total connected load for Block B?"* → routed to text-to-SQL over the ingested load schedules → `1,234.30 kW` with a per-panel breakdown.

Built entirely by collaborating with Claude Code — no hand-written code. Started from [The AI Automators' Agentic RAG Masterclass](https://www.youtube.com/watch?v=xgPWCuqLoek) and extended well beyond the course.

## What It Does

**Chat**
- Threaded conversations with SSE streaming, stop button, and markdown rendering
- Tool-activity display — see which tool the agent picked and why
- Collapsible sub-agent reasoning sections
- Dark / light / system theme

**Documents**
- Drag-and-drop upload with live processing status (polling)
- File explorer with folders, breadcrumbs, and context menus
- Two scopes: personal documents and shared (global) documents, enforced by Row-Level Security
- Metadata badges (document type, topic, keywords, entities…) extracted by the LLM at ingest

**Ingestion pipeline**
- [Docling](https://github.com/docling-project/docling) parsing — layout-aware, OCR, 30+ formats (PDF, DOCX, PPTX, XLSX, images…)
- Record Manager deduplication: identical file → skip, changed file → re-ingest, new file → create
- CSV/XLSX rows also land in a `structured_data` table for SQL querying (smart header detection, typed columns)
- Chunking → `gemini-embedding-2` embeddings (1536 dims, migration 022) → pgvector

**Retrieval**
- Hybrid search: vector (pgvector) + keyword (tsvector) fused with Reciprocal Rank Fusion
- Optional reranking: Cohere Rerank, Gemini Decision or Gemini (LLM-as-judge), with a fallback and a monthly limit per ranker
- Metadata filtering — manual via UI filter bar, or agentic (the LLM picks filters itself)
- Table routing for text-to-SQL: a deterministic scorer picks the two or three structured
  tables a question needs, so the SQL prompt carries those schemas instead of every table's
  (see [Table cards](#table-cards) — optional, the app runs without them)

**Agentic tools** — the LLM decides per message which tool (if any) to call:

| Tool | What it does |
|---|---|
| `search_documents` | Hybrid semantic + keyword search over document chunks |
| `query_structured_data` | Text-to-SQL over ingested spreadsheets (DuckDB in-memory) |
| `web_search` | Tavily web search fallback |
| `analyze_document` | Sub-agent reads an entire document in isolated context |
| Explorer sub-agent | 5 file-system-style tools: `tree`, `list_files`, `glob`, `grep`, `read_document` |

**Admin settings UI**
- Model picker (fetched live from the Gemini API), LLM + LangSmith config
- Toggles for hybrid search, reranking (+ provider), text-to-SQL, web search
- Editable metadata extraction schema

## Architecture

```
User message
     │
     ▼
Gemini call #1 (non-streaming, tools enabled) — picks a tool, or answers directly
     │
     ├── search_documents ──► embed query → hybrid RPC (vector + keyword + RRF) → rerank
     ├── query_structured_data ──► generate SQL → DuckDB over structured_data → result table
     ├── web_search ──► Tavily API → formatted results with sources
     └── analyze_document ──► sub-agent Gemini call with full document context
     │
     ▼
Tool result injected into system prompt
     │
     ▼
Gemini call #2 (streaming, no tools) ──► answer streamed to the browser via SSE
```

Design principles (see [CLAUDE.md](./CLAUDE.md)):
- **No LangChain / LangGraph** — raw SDK calls, hand-rolled orchestration in plain Python
- **Stateless completions** — chat history stored in Postgres and sent explicitly
- **RLS everywhere** — users only ever see their own data (plus shared global docs)

## Agent mode (default since v1.5)

The diagram above is the **classic pipeline**. Since v1.5 the app answers in **agent mode** by
default: one model answers each question in one conversation. It sees an index of the tables and
document folders and four read-only tools - `describe_table`, `run_sql`, `search_docs` (the hybrid
search and reranker above) and `read_document` - and decides for itself where to look, up to 16
tool calls or 180 seconds. This path has no table router, no SQL loop and no answer-rule blocks:
what the model needs to know about the data lives in the data (table cards, manifests).

- **Default model:** Claude Sonnet 5.6 (`ANTHROPIC_API_KEY`). `AGENT_MODEL` picks another:
  `anthropic:<id>`, `gemini:<id>` or `openrouter:<id>` (OpenRouter requests refuse low-precision
  and data-retaining hosts). `AGENT_MAX_STEPS` and `AGENT_TIME_BUDGET_S` change the limits.
- **No key:** if the agent model cannot be built (no key, no SDK), the app logs a warning and
  answers with the classic pipeline - except in a chat limited to some of your buildings, which gets
  an error instead, because the classic pipeline cannot narrow by building.

Measured on 100 hard questions about one building (20 + 50 + 30, the last 30 written after agent
mode was built), one run per model, every miss checked by hand, 2026-11-07 to 2026-11-09:

| Agent-mode model | Score /100 | Cost / question | Time / question |
|---|---|---|---|
| Claude Sonnet 5.5 + Cohere rerank (the default until 5.6) | **97** | ~$0.07 | ~39 s |
| Claude Sonnet 5.5, no rerank | 95 | ~$0.07 | ~30 s |
| Gemini 3.8 Flash | 94 | ~$0.10 | ~94 s |
| Claude Opus 5.5, low effort | 93 | ~$0.07 | ~30 s |
| DeepSeek V4.1 Flash | 92 | ~$0.003 | ~54 s |
| GLM 5.3 FlashX | 91 | ~$0.015 | ~60 s |
| MiniMax M3.1 Flash | 91 | ~$0.014 | ~82 s |

One run each, so a 1-2 point gap is within run-to-run noise. The questions encode one building's
facts and are kept privately with that corpus.

**Speed (v1.5.1).** The times above are v1.5's. v1.5.1 makes three changes:
- The tool calls one model turn asks for now run at the same time.
- Each tool's start and finish reach the chat as they happen.
- The tables are loaded into DuckDB in batches and kept between questions until the user's data changes.

On the first 20 questions with Sonnet 5.5 + Cohere, the same answers came back faster: 33.0 → 15.8 s per question on average, with the first step on screen after about 2.6 s. That is one run each, scored by hand as 19/20 before and after. The answer text itself still arrives at the end of the turn, because Claude Sonnet 5.5 holds a turn's text until it knows no tool call follows.

**Several buildings, better search (v1.6).** Documents and tables carry a building, and each chat has
tick boxes for the buildings it may use, fixed after the first message. Document search was rebuilt:
- One embedding and one ranking call per search, however many buildings are ticked, or a look over every folder at once.
- Passages are shown to the model whole (up to 6,000 characters). They were cut at 1,500, which hid the fact the search had found.
- Embeddings moved to `gemini-embedding-2`, with the file's name in front of each passage. On 510 questions with a known
  passage, it was among the first 32 for 483, against 434 before.
- `RERANK_PROVIDER`, `RERANK_FALLBACK`, `RERANK_COHERE_MODEL` and `RERANK_MONTHLY_LIMITS` choose the ranker, its stand-in,
  and how many calls a month each may take.
- Tables are read in parts and slow or dropped database reads are tried again; a failed query's reply lists the real columns.

On 12 hard questions across two buildings, checked by hand: 10 right before the new search, 12 after, at about $0.32 and 70 s each
(20 ordinary questions: about $0.09 and 23 s). One run each.

**Upgrading from v1.5:** stop the app, run migration 026, then `python scripts/reembed_all.py`. Vectors of the two embedding
models cannot be mixed: without that step searches return nonsense and no error.

### Turning it off: `AGENT_MODE=0`

`AGENT_MODE=0` (or `false`, `off`, `no`) brings back the classic pipeline exactly as it was in
v1.4 - tool choice, table router, SQL verifying loop and answer rules, with the v1.4 switches
(`PLAN_FIRST`, `LLM_PROVIDER_*`). It cannot narrow by building, so a chat limited to some of your
buildings gets an error instead of an answer. What you gain and lose:

| | Agent mode (default) | Classic pipeline (`AGENT_MODE=0`) |
|---|---|---|
| Score on the same 100 questions | 97 (Sonnet 5.5) | 88 with Sonnet 5.5 + `PLAN_FIRST=1` (20 + 48 + 20; 3 of the newest 30 timed out); 10 of the first 20 on Gemini Flash-Lite |
| Cost per question | ~$0.07 on Sonnet 5.5 | ~$0.22 with Sonnet 5.5 + plan-first; about 1 cent on Gemini Flash-Lite |
| Keys needed | Anthropic (or the key of the model you pick) | Gemini only, unless roles are switched to Claude |
| How it decides | the model picks its own steps, so the path can vary between runs | a deterministic router and guards, each rule covered by tests |
| A new corpus | needs good table cards and manifests, no new prompt rules | its prompt-rule blocks were tuned on one corpus, so a new one may need new rules |

**Turn it off when** there is no Anthropic key, cost per question matters more than accuracy on hard
multi-step questions (the classic pipeline on Gemini Flash-Lite is the cheapest way to run), or you
need the deterministic guards. **What it costs you:** lower scores on hard questions, and more
prompt rules to maintain.

**Known limits of agent mode:** it can take a figure from a table when a document states a
different one (a maintenance interval, for example); document finds lean on the reranker (without
it, search falls back to fusion order); and about 7 cents a question on Sonnet 5.5 is several times
the classic pipeline on a Flash-Lite model.

## Tech Stack

| Layer | Tech |
|---|---|
| Frontend | React, TypeScript, Vite, Tailwind v4, shadcn/ui |
| Backend | Python, FastAPI, SSE (sse-starlette) |
| Database | Supabase — Postgres, pgvector, Auth, Storage, RLS |
| LLM | Agent mode: Claude Sonnet 5.6 via the `anthropic` SDK (default; `AGENT_MODEL` picks another). Classic pipeline: Google Gemini via native `google-genai` SDK (model configurable in admin settings) |
| Doc parsing | Docling (layout analysis + OCR, GPU-accelerated) |
| Text-to-SQL | DuckDB (in-memory) |
| Web search | Tavily |
| Reranking | Gemini or Cohere (optional) |
| Observability | LangSmith |

## Table cards

The table router scores a question against one **card** per structured table — what the table
holds, its columns, a sample of its values, and its declared joins. Cards are **not produced by
this app**: they come from a separate document-preparation step that reads verified source
documents, and they are published into the `table_cards` table (migration 025), keyed by user.
They are deliberately not committed here — a card carries sample values from the owner's own
data, and this repository is public.

**The app runs without them.** `_load_table_cards()` tries the database, then an optional local
`backend/app/data/table_cards.json` (gitignored), then gives up and returns an empty list — every
step degrades, none raises. With no cards, `execute_sql_query` skips the routing block entirely
and sends the SQL generator the schema of *every* structured table the user owns, which is what
it did before the router existed. `select_tables(question, [])` returns `[]` by construction.
So: no cards → correct answers, larger prompts; cards → the same answers on a pruned schema.

## Testing & Evals

| Suite | Size | Command | Needs |
|---|---|---|---|
| Backend validation | 112 tests | `cd backend && venv/Scripts/python scripts/test_all.py` | backend on :8001 + Supabase |
| Backend unit tests | 61 standalone scripts | `cd backend && venv/Scripts/python -X utf8 tests/test_table_router.py` (one per file) | nothing — no network, no keys |
| Frontend E2E (Playwright) | 26 tests | `cd frontend && npx playwright test e2e/full-suite.spec.ts` | backend (:8001) + frontend (:5173) |

The LLM-driven **evaluation question banks are not in this repository**. They encode one
building's verified facts as ground truth, so they are specific to that corpus rather than to
this app, and they are kept privately with it. The results they produced are quoted here as
measurements of that corpus on that date, not as properties of the code:
as of **2026-07-22 (`v1.1`)** the two suites reached two consecutive 100% runs — 57/57 on the
load-schedule SQL matrix and 136/136 on document QA; on **2026-09-06** the project's retrieval
ruler measured 42/43 on its holdout split, twice, after the neighbouring-value fix listed under
`v1.2` below.

## Getting Started

1. **Supabase** — create a project, then run every file in `backend/migrations/` in the SQL
   Editor, in filename order, **001 through 025**. Notes: there are two `021_` files (run both:
   `021_admin_test_user.sql` and `021_fix_vector_index.sql`); `022` widens the embedding column
   to 1536 dims and must be applied before any document is ingested (it drops and recreates the
   column and both search RPCs); `023`–`025` add chunk identity, global-scope search and the
   router's `table_cards` table. `017` does not exist — the sequence skips it.
2. **Backend**
   ```bash
   cd backend
   python -m venv venv
   venv/Scripts/pip install -r requirements.txt   # Windows; use venv/bin/pip on macOS/Linux
   ```
   Create `backend/.env` (copy `backend/.env.example` and fill it in):
   ```
   SUPABASE_URL=...
   SUPABASE_ANON_KEY=...
   SUPABASE_SERVICE_ROLE_KEY=...
   GEMINI_API_KEY=...
   ANTHROPIC_API_KEY=...             # agent mode's default model; without it the classic pipeline answers
   LANGSMITH_API_KEY=...             # optional, for tracing
   LANGSMITH_PROJECT=...             # optional
   TEST_USER_ADMIN_PASSWORD=...      # optional, only needed to run the backend tests
   ```
   Tavily (web search) and Cohere (reranking) keys are **not** env vars — set them in the admin **Settings** UI.

   Run: `venv/Scripts/python -m uvicorn app.main:app --port 8001`
3. **Frontend**
   ```bash
   cd frontend
   npm install
   ```
   Create `frontend/.env.local` (copy `frontend/.env.example` and fill it in):
   ```
   VITE_SUPABASE_URL=...
   VITE_SUPABASE_ANON_KEY=...
   ```
   Run: `npm run dev` → open http://localhost:5173
4. Sign up, promote your user to admin (`profiles.is_admin = true` in Supabase), configure models/tools in **Settings**, upload documents, and start asking questions.

## Project History

Built in public, checkpoint by checkpoint — each tag is a working snapshot you can check out:

| Tag | Milestone |
|---|---|
| `Module-2-With-Settings` … `Module-8-Sub-Agents` | Course modules: BYO retrieval, record manager, metadata + auto-filter, Docling, hybrid search, additional tools, sub-agents |
| `Episode-1-Complete` | End of Episode 1 (Modules 1–8) |
| `v1.0` | File explorer milestone — folders, two-scope RLS, 5 exploration tools, explorer sub-agent |
| `v1.1` | Eval hardening — 57-case SQL/routing matrix + 136-case doc-QA audit, both at two consecutive 100% runs |
| `v1.2` | Retrieval hardening — place-aware table router (a room named in the question reaches the tables whose rows carry a location), router cards read from Supabase instead of a repo file, Cohere reranking, migrations 022–025 (1536-dim embeddings, chunk identity, global-scope search, `table_cards`), and an answer fix that stops a neighbouring column's value standing in for the one asked for |
| `v1.3` | Measured answering — every SQL result states its shape (rows, shown, distinct items) so a cut-off list is never described as whole; the tool menu lists every table (a cap of 40 had hidden 29 of 69); router cards are read in a fixed order (a republish had reshuffled 39 of 70 routes); a room named by its printed name reaches its tables; change-impact questions walk the dependency graph; a bounded SQL verifying loop (`SQL_LOOP_MAX_STEPS`, default 3 — empty, identifier-less or failed results are re-queried with a code-built instruction, counts are cross-checked against the documents) with a runaway-SQL guard; every UNION recommendation withdrawn from the SQL prompt. The evaluation ruler grew from 183 to 276 cards with a measured 7.5 % noise floor; same-instrument gains are +4 of 70 shape questions and +4 of 82 holdout. Known limits are listed in the doc-prep project's `LIMITATIONS.md` |
| `v1.4` | Measured on hard questions - the router finds a row by the identifier printed on it (SQL recall 72 % -> 88 % at top 3), a stable tool menu, plan-first answers (`PLAN_FIRST=1`), a Claude provider path (`LLM_PROVIDER_*`) and a guard against filters on places the question never named; every new behaviour behind a switch, off by default |
| `v1.5` | Agent mode on by default - one model (Claude Sonnet 5.5) with an index and four read-only tools answers each question: 97/100 on 100 hard questions, against 88 for the best classic-pipeline configuration, at about a third of its cost per question. `AGENT_MODE=0` returns the classic pipeline; it also answers, with a warning, when the agent model's key is missing. See [Agent mode](#agent-mode-default-since-v15) |
| `v1.5.1` | Agent mode, faster: a turn's tool calls run at the same time, tool progress streams to the chat, and tables load into DuckDB in batches and stay loaded between questions until the data changes - 33.0 -> 15.8 s per question on 20 hard questions, same answers (19/20 by hand before and after) |
| `v1.6` | Several buildings in one app, chosen per chat; document search rebuilt (whole passages, `gemini-embedding-2`, a choice of rankers with limits); Claude Sonnet 5.6; steadier database reads and clearer query errors. Needs migration 026 and a re-embed, see [Agent mode](#agent-mode-default-since-v15) |

## Docs

- [PRD.md](./PRD.md) — original product requirements (the 8 course modules)
- [CLAUDE.md](./CLAUDE.md) — rules and context for Claude Code
- `backend/migrations/*.sql` — each migration's header records why it exists and what it changes

## Credits & Community

This project follows [The AI Automators' Claude Code Agentic RAG Masterclass](https://www.youtube.com/watch?v=xgPWCuqLoek) — a course where you don't write the code, you direct Claude Code and course-correct. Join builders creating production-grade AI systems at [The AI Automators community](https://www.theaiautomators.com/).

## License

MIT. See [LICENSE](LICENSE).
