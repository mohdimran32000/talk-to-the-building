import hashlib
import logging
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import List, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel
from langsmith import traceable

from app.services.llm_config import apply_llm_seed
from app.services.settings import get_llm_api_key, get_llm_model, get_reranking_provider, get_cohere_api_key

logger = logging.getLogger(__name__)

COHERE_MODEL = "rerank-v3.5"  # the abstain gate's cut-off scores were measured on this one


class ChunkRelevance(BaseModel):
    index: int
    score: float


class RerankResult(BaseModel):
    rankings: list[ChunkRelevance]


# Relevance scoring is a cheap classification task — pin a fast non-thinking
# model instead of the (possibly thinking) chat model; measured 21.5s/rerank on
# gemini-3-flash-preview vs a few seconds on flash-lite. The "-latest" alias
# (not a pinned dated model) because Google retires dated lite models for new
# API accounts ("gemini-2.5-flash-lite is no longer available to new users").
RERANK_MODEL = "gemini-flash-lite-latest"


def _gemini_order(query: str, chunks: List[str], top_k: int) -> List[int]:
    """Use Gemini to score each chunk's relevance to the query; the best `top_k` indices."""
    client = genai.Client(api_key=get_llm_api_key())
    model = RERANK_MODEL

    # Score on a bounded, query-focused snippet — full OCR-table chunks (median
    # ~3.6k chars, max ~21k) make the scoring call slow for no ranking gain,
    # but a plain head-truncation hides evidence that sits deep in a chunk
    # (e.g. a warranty letter at offset ~5k of a 7k chunk). So: head + a
    # window around the first query-term hit beyond the head.
    def _snippet(chunk: str) -> str:
        head = chunk[:600]
        low = chunk.lower()
        # One window per DISTINCT query term's first hit (longest terms first —
        # a rarity proxy). First+last-only windowing left a gap in the middle
        # where the decisive fact often sits (e.g. "12 months" between an early
        # heading mention and a late T&C paragraph).
        terms = sorted({t for t in query.lower().split() if len(t) >= 4},
                       key=len, reverse=True)
        windows, covered = [], []
        for t in terms:
            if len(covered) >= 3:
                break
            pos = low.find(t, 600)
            if pos == -1:
                continue
            start = max(600, pos - 200)
            if any(abs(start - c) < 500 for c in covered):
                continue
            covered.append(start)
            windows.append(chunk[start:start + 500])
        if not windows:
            return chunk[:1200]
        return head + " […] " + " […] ".join(windows)

    chunk_list = "\n\n".join(
        f"[Chunk {i}]: {_snippet(chunk)}"
        for i, chunk in enumerate(chunks)
    )

    prompt = f"""Score each chunk's relevance to the query on a scale of 0.0 (irrelevant) to 1.0 (highly relevant).

Relevance means the chunk ANSWERS the query, not merely shares its topic:
- A chunk that states the exact requested value (a duration, count, model, name, date) for the exact subject asked about scores 0.9-1.0.
- Chunks about the same topic but a DIFFERENT subject (e.g. another vendor's warranty when the query names a specific vendor) score at most 0.4.
- Chunks that only discuss related terms without the requested fact score at most 0.5.

Query: {query}

{chunk_list}

Return a JSON object with a "rankings" array, one entry per chunk. Each element should have "index" (chunk number) and "score" (0.0-1.0). Include every chunk — do not filter."""

    from app.services.llm_usage import generate_with_usage

    response = generate_with_usage(
        client,
        model=model,
        contents=prompt,
        config=apply_llm_seed(types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=RerankResult,
            temperature=0.0,
        )),
        name="rerank_llm",
    )
    result = RerankResult.model_validate_json(response.text)
    sorted_rankings = sorted(result.rankings, key=lambda r: r.score, reverse=True)[:top_k]
    return list(dict.fromkeys(r.index for r in sorted_rankings if 0 <= r.index < len(chunks)))


def _rerank_gemini(query: str, chunks: List[str], top_k: int) -> List[str]:
    return [chunks[i] for i in _gemini_order(query, chunks, top_k)]


def _rerank_cohere_scored(query: str, chunks: List[str], top_k: int, attempts: int = 3):
    """The best `top_k` (text, score) pairs; the first `top_k` unscored when there is no key."""
    api_key = get_cohere_api_key()
    if not api_key:
        logger.warning("Cohere API key not set, skipping reranking")
        return [(c, None) for c in chunks[:top_k]]
    return [(chunks[i], score) for i, score in _cohere_results(query, chunks, top_k, api_key, attempts)]


def _cohere_results(query: str, chunks: List[str], top_n: int, api_key: str, attempts: int = 3,
                    model: str = COHERE_MODEL) -> list:
    """[(index, score)], best first. Cohere rerank, keeping the relevance scores and retrying transient failures.

    The scores were thrown away before. They are the only calibrated signal the
    system has for "none of this actually answers the question", which is what
    the abstain gate needs.

    Retry matters because the previous behaviour returned the unranked RRF top-k
    on ANY exception, with a log line and no signal to the caller - so a Cohere
    blip and a good rerank were indistinguishable downstream.

    A 4xx response (bad/expired key, malformed request, exhausted quota) is
    the one class of failure retrying cannot fix, so it is raised immediately
    on the first attempt rather than retried — see the `status_code` check
    below.
    """
    import cohere, time
    # cohere 7.0.8 defaults to a 300s request timeout AND retries internally,
    # so with no override here a single hung/rate-limited call plus this
    # function's own 3 attempts could take ~15 minutes to reach the RRF
    # fallback below — measured against the owner's exhausted-quota key
    # (2026-08-29). A short client-side timeout plus max_retries=0 hands ALL
    # retry policy to the loop below, which (unlike the client) can tell a
    # transient failure apart from a 4xx that will never succeed.
    client = cohere.ClientV2(api_key=api_key, timeout=10.0, max_retries=0)
    last = None
    for attempt in range(attempts):
        try:
            resp = client.rerank(model=model, query=query,
                                 documents=chunks, top_n=top_n)
            return [(r.index, float(r.relevance_score)) for r in resp.results]
        except Exception as e:
            last = e
            status = getattr(e, "status_code", None)
            if status is not None and 400 <= status < 500:
                # Not transient — a bad/expired key (401) or a malformed
                # request (400) will fail identically on every retry, and an
                # exhausted quota surfaces as a 4xx too. Fail fast instead of
                # burning the full retry budget on something retrying can
                # never fix.
                logger.warning(f"Cohere rerank failed with {status} (not retrying — "
                                f"not a transient failure): {e}")
                raise
            logger.warning(f"Cohere rerank attempt {attempt + 1}/{attempts} failed: {e}")
            if attempt < attempts - 1:
                time.sleep(2 ** attempt)
    raise last


@traceable(name="rerank_chunks_scored", run_type="chain")
def rerank_chunks_scored(query: str, chunks: List[str], top_k: int = 5):
    """Reranked (text, score) pairs. score is None when reranking did not run."""
    if len(chunks) <= top_k:
        return [(c, None) for c in chunks]
    provider = get_reranking_provider()
    if provider not in ("cohere", "gemini"):
        order = rank_order(query, chunks)
        return [(chunks[i], None) for i in (range(len(chunks)) if order is None else order)][:top_k]
    if not _reserve(provider):
        return [(c, None) for c in chunks[:top_k]]
    try:
        if provider == "cohere":
            scored = _rerank_cohere_scored(query, chunks, top_k)
        else:
            scored = [(c, None) for c in _rerank_gemini(query, chunks, top_k)]
        _finish(provider, 0)
        return scored
    except Exception as e:
        _finish(provider, None)
        logger.warning(f"Reranking failed ({provider}) after retries, "
                       f"falling back to RRF order: {e}")
        return [(c, None) for c in chunks[:top_k]]


@traceable(name="rerank_chunks", run_type="chain")
def rerank_chunks(query: str, chunks: List[str], top_k: int = 5) -> List[str]:
    """Backwards-compatible: reranked chunk texts only."""
    return [t for t, _ in rerank_chunks_scored(query, chunks, top_k)]


# ---------------------------------------------------------------------------
# Every passage in order - what the agent's search asks for (agent_search.py)
# ---------------------------------------------------------------------------
DECISION_MODEL = "gemini-decision-2"
DECISION_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
# What the ranker reads of each passage, and of all of them together: a request takes 262,144 tokens.
DECISION_PASSAGE_CHARS = 3_000
DECISION_TOTAL_CHARS = 600_000


def _post_json(url: str, headers: dict, body: dict) -> dict:
    import httpx
    r = httpx.post(url, headers=headers, json=body, timeout=30.0)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def _cohere_order(query: str, chunks: List[str]) -> tuple:
    api_key = get_cohere_api_key()
    if not api_key:
        raise RuntimeError("no Cohere API key is set")
    model = os.environ.get("RERANK_COHERE_MODEL", "").strip() or COHERE_MODEL
    return [i for i, _ in _cohere_results(query, chunks, len(chunks), api_key, model=model)], 0


def _decision_order(query: str, chunks: List[str]) -> tuple:
    """Gemini's decision model: one request holds every passage and one yes/no question about each;
    the probability of yes is the score. A passage it did not answer for goes last."""
    from app.services.agent_search import focus_excerpt
    cap = min(DECISION_PASSAGE_CHARS, DECISION_TOTAL_CHARS // max(1, len(chunks)))
    passages = "\n\n".join(f"[P{i}] {focus_excerpt(query, c, cap)}" for i, c in enumerate(chunks))
    body = {"model": DECISION_MODEL,
            "input": f"SEARCH: {query}\n\nPASSAGES from building records:\n\n{passages}",
            "questions": {f"p{i}": {"type": "noul", "instructions":
                                    f"Does passage [P{i}] state facts that answer the SEARCH?"}
                          for i in range(len(chunks))}}
    reply = _post_json(DECISION_URL, {"x-goog-api-key": get_llm_api_key()}, body)
    answers = reply.get("answers") or {}
    scores = [(answers.get(f"p{i}") or {}).get("noul") for i in range(len(chunks))]
    if not any(s is not None for s in scores):
        raise RuntimeError("the decision model answered for no passage")
    order = sorted(range(len(chunks)), key=lambda i: -(scores[i] if scores[i] is not None else -1.0))
    return order, (reply.get("usage") or {}).get("total_input_tokens") or 0


# ---------------------------------------------------------------------------
# What each ranker was used for this month, and the limit set for it. A small SQLite file, because
# searches run at the same time (threads, and more than one program): each count is one atomic step.
# ---------------------------------------------------------------------------
def _usage_file() -> Path:
    return Path(os.environ.get("RERANK_USAGE_FILE", "").strip()
                or Path(__file__).resolve().parents[2] / ".ranker_usage.db")


def _this_month() -> str:
    return date.today().strftime("%Y-%m")


def _usage_sql(sql: str, *values) -> tuple:
    """(rows, rows changed) of one statement on the usage file."""
    with closing(sqlite3.connect(_usage_file(), timeout=10, isolation_level=None)) as con:
        con.execute("CREATE TABLE IF NOT EXISTS usage (month TEXT, ranker TEXT, calls INTEGER, tokens INTEGER, "
                    "PRIMARY KEY (month, ranker))")
        cur = con.execute(sql, values)
        return cur.fetchall(), cur.rowcount


def ranker_usage() -> dict:
    """{ranker: {"calls": n, "tokens": n}} for this month. Cohere is counted per key, named by a
    fingerprint: its free keys each have their own monthly limit."""
    try:
        rows, _ = _usage_sql("SELECT ranker, calls, tokens FROM usage WHERE month = ?", _this_month())
        return {ranker: {"calls": calls, "tokens": tokens} for ranker, calls, tokens in rows}
    except sqlite3.Error as e:
        logger.warning("ranking: the usage count could not be read (%s)", e)
        return {}


def _usage_name(provider: str) -> str:
    if provider != "cohere":
        return provider
    return "cohere:" + hashlib.sha256((get_cohere_api_key() or "").encode()).hexdigest()[:8]


def _limit(provider: str) -> Optional[int]:
    """RERANK_MONTHLY_LIMITS, e.g. "cohere=900, gemini-decision=20000": calls a month; unnamed = no limit."""
    for part in os.environ.get("RERANK_MONTHLY_LIMITS", "").split(","):
        name, _, n = part.partition("=")
        if name.strip() == provider and n.strip().isdigit():
            return int(n)
    return None


def _reserve(provider: str) -> bool:
    """Take one call from this month's limit; False when none is left. `_finish` must follow. A count
    that cannot be kept is logged and never stops a search."""
    limit = _limit(provider)
    try:
        taken = limit != 0 and _usage_sql(
            "INSERT INTO usage VALUES (?1, ?2, 1, 0) ON CONFLICT (month, ranker) DO UPDATE SET calls = calls + 1 "
            "WHERE ?3 IS NULL OR calls < ?3", _this_month(), _usage_name(provider), limit)[1] == 1
    except sqlite3.Error as e:
        logger.warning("ranking: the usage count was not saved (%s)", e)
        return True
    if not taken:
        logger.warning("ranking: %s is at its limit of %d calls this month, not called", provider, limit)
    elif limit and (ranker_usage().get(_usage_name(provider)) or {}).get("calls") == int(limit * 0.8):
        logger.warning("ranking: %s has used %d of its %d calls this month", provider, int(limit * 0.8), limit)
    return taken


def _finish(provider: str, tokens: Optional[int]) -> None:
    """The reserved call is over: add its tokens, or give the call back when it failed (None)."""
    try:
        _usage_sql("UPDATE usage SET calls = calls + ?, tokens = tokens + ? WHERE month = ? AND ranker = ?",
                   -1 if tokens is None else 0, tokens or 0, _this_month(), _usage_name(provider))
    except sqlite3.Error as e:
        logger.warning("ranking: the usage count was not saved (%s)", e)


_ORDERS = {"cohere": _cohere_order, "gemini-decision": _decision_order,
           "gemini": lambda query, chunks: (_gemini_order(query, chunks, len(chunks)), 0)}


@traceable(name="rank_order", run_type="chain")
def rank_order(query: str, chunks: List[str]) -> Optional[List[int]]:
    """Every passage's index, best first, or None when no ranker answered. RERANK_PROVIDER, or else the
    provider in the settings, is asked first; RERANK_FALLBACK names the one to ask when it fails (a
    trial key's limit, say)."""
    first = os.environ.get("RERANK_PROVIDER", "").strip() or get_reranking_provider()
    tried = dict.fromkeys(p for p in (first, os.environ.get("RERANK_FALLBACK", "").strip()) if p)
    for provider in tried:
        order_by = _ORDERS.get(provider)
        if order_by is None:
            logger.warning("ranking: unknown provider %r", provider)
            continue
        if not _reserve(provider):
            continue
        tokens = None
        try:
            order, tokens = order_by(query, chunks)
            if chunks and not order:
                tokens = None
                raise RuntimeError("it ranked no passage")
        except Exception as e:  # noqa: BLE001 - a search without ranking still beats no search
            logger.warning("ranking failed (%s): %s", provider, str(e)[:300])
            continue
        finally:
            _finish(provider, tokens)
        named = set(order)
        return order + [i for i in range(len(chunks)) if i not in named]
    return None
