"""agent_search.py - the agent's document search: over several buildings, or every folder at once.

One search costs one embedding and one ranking call, however many buildings or folders it covers:
the candidates are fetched per building (so a large building cannot crowd out a small one), ranked
together, and handed back per building or per folder. Cohere scores each passage on its own, so ranking
them together gives the same order inside a building as ranking each building apart; Gemini Decision
reads all the passages of a request at once, so there the order can differ a little.
"""
import collections
import logging
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Passages per building that go to the ranker, which picks the ones the model reads.
RANK_POOL = 32
# Passages fetched per building when every folder is asked at once (1,000 is the most the database
# hands back; it takes about half a second and reaches folders that 200 missed), and how many of a folder's passages go to the ranker.
SWEEP_ROWS = 1_000
SWEEP_PER_FOLDER = 2
# A database call that loses its connection, or that the database stops for taking too long, is tried
# again this many times.
RETRIES = 2
RETRY_WAIT_S = 0.4

_STATEMENT_TIMEOUT = "57014"

SEGMENT_CHARS = 240
FIRST_LINE_CHARS = 300
CUT = " […] "
_COMMON = frozenset("""the and for are was were what which with from that this have has does did how many much
where when who whom into onto each both all any our your their its they them then than there per not say list
show give tell name names""".split())


def _one_line(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _query_terms(query: str) -> list:
    """The query's telling words, shortened so 'warranties' also finds 'warranty'."""
    out = []
    for word in re.findall(r"\w+", str(query).lower()):
        if word in _COMMON or (len(word) < 3 and not word.isdigit()):
            continue
        for end in ("ies", "ing", "ed", "es", "s", "y"):
            if word.endswith(end) and len(word) - len(end) >= 4:
                word = word[:-len(end)]
                break
        out.append(word)
    return list(dict.fromkeys(out))


def _segments(text) -> list:
    """The passage's lines, long ones broken at a space, so a piece can be shown on its own."""
    out = []
    for line in str(text or "").splitlines():
        line = _one_line(line)
        while len(line) > SEGMENT_CHARS * 1.5:
            at = line.rfind(" ", SEGMENT_CHARS // 2, SEGMENT_CHARS)
            at = at if at > 0 else SEGMENT_CHARS
            out.append(line[:at])
            line = line[at:].strip()
        if line:
            out.append(line)
    return out


def focus_excerpt(query: str, text, cap: int) -> str:
    """`text` on one line, at most `cap` characters: whole when it fits, else its first line (a
    heading, or a table's column names) and the pieces that match the query best, in their order.

    Showing a long passage's first characters instead hid the fact the search had found."""
    whole = _one_line(text)
    if cap <= 0:
        return ""
    if len(whole) <= cap:
        return whole
    if cap < 100:
        return whole[:cap]
    cap -= len(CUT)  # room for the mark at the end
    pieces = _segments(text)
    first = pieces[0]
    pieces[0] = first[:min(FIRST_LINE_CHARS, max(80, cap // 4))]
    low = [p.lower() for p in pieces]
    weight = {}
    for term in _query_terms(query):
        n = sum(term in p for p in low)
        if n:
            weight[term] = math.log(1 + len(pieces) / n)  # a rarer word says more
    base = [sum(w for t, w in weight.items() if t in p) for p in low]
    kept, used, shown = {0}, len(pieces[0]), collections.Counter()
    left = set(range(1, len(pieces)))

    def value(i):
        # A word already shown counts half as much again each time; a neighbour of a kept match gains.
        own = sum(w * 0.5 ** shown[t] for t, w in weight.items() if t in low[i])
        near = max((0.35 * base[j] for j in (i - 1, i + 1) if j in kept), default=0.0)
        return own + near, -i

    while left:
        i = max(left, key=value)
        left.discard(i)
        if used + len(pieces[i]) + len(CUT) > cap:
            if value(i)[0] <= 0:
                break
            continue
        kept.add(i)
        used += len(pieces[i]) + len(CUT)
        shown.update(t for t in weight if t in low[i])
    order = sorted(kept)
    out = pieces[0]
    for a, b in zip(order, order[1:]):
        whole_a = a > 0 or pieces[0] == first
        out += (" " if b == a + 1 and whole_a else CUT) + pieces[b]
    return out if order[-1] == len(pieces) - 1 > 0 else out + CUT.rstrip()


def _fetch(query, embedding, user_id, sb, count, buildings) -> List[dict]:
    """One building set's best passages, from the search the app already uses."""
    import httpx
    from postgrest.exceptions import APIError
    from app.services.openai_client import SEARCH_ROWS_MIN, search_rows
    # After a stop: a large request is asked again for SEARCH_ROWS_MIN, a normal one as it was (the first
    # try has warmed the database). The last try takes few rows, however found: some passages beat none.
    asks = [(count, SEARCH_ROWS_MIN), (min(count, SEARCH_ROWS_MIN), SEARCH_ROWS_MIN), (min(count, RANK_POOL), 0)]
    stopped = 0
    for attempt in range(RETRIES + 1):
        try:
            want, at_least = asks[min(stopped, len(asks) - 1)]
            return search_rows(query, embedding, user_id, sb, want, buildings=buildings, at_least=at_least)
        except httpx.TransportError as e:
            if attempt == RETRIES:
                raise
            logger.warning("document search: the database connection dropped, trying again (%s)", e)
            time.sleep(RETRY_WAIT_S * (attempt + 1))
        except APIError as e:
            if str(getattr(e, "code", "")) != _STATEMENT_TIMEOUT or attempt == RETRIES:
                raise
            stopped += 1
            logger.warning("document search: the database stopped a search that took too long, trying again")


def _candidates(query, user_id, sb, sets, count) -> list:
    """[passages of set 1, passages of set 2, ...] on one embedding."""
    from app.services.ingestion import TASK_TYPE_QUERY, embed_text
    embedding = embed_text(query, TASK_TYPE_QUERY)
    if len(sets) == 1:
        return [_fetch(query, embedding, user_id, sb, count, sets[0])]
    with ThreadPoolExecutor(max_workers=min(4, len(sets))) as pool:
        return list(pool.map(lambda s: _fetch(query, embedding, user_id, sb, count, s), sets))


def _ranked(query, hits: list) -> list:
    """The hits, best first; their own order when ranking is off or did not run."""
    from app.services import reranker
    from app.services.settings import get_reranking_enabled
    if len(hits) < 2 or not get_reranking_enabled():
        return hits
    order = reranker.rank_order(query, [h["content"] for h in hits])
    return hits if order is None else [hits[i] for i in order]


def search_buildings(query, user_id, supabase_client, buildings, top_k) -> Dict[Optional[str], List[dict]]:
    """{building: its best `top_k` passages, best first}. A building of None means no narrowing."""
    from app.services.settings import get_reranking_enabled
    if not buildings:
        return {}
    count = max(top_k, RANK_POOL) if get_reranking_enabled() else top_k
    lists = _candidates(query, user_id, supabase_client, [None if b is None else [b] for b in buildings], count)
    hits, seen = [], set()
    for b, rows in zip(buildings, lists):
        for h in rows:
            if (b, h["content"]) not in seen:  # a page copied inside a building takes one place
                seen.add((b, h["content"]))
                hits.append(dict(h, building=b))
    ranked = _ranked(query, hits)
    return {b: [h for h in ranked if h["building"] == b][:top_k] for b in buildings}


def search_folders(query, user_id, supabase_client, folders_of: Callable[[set], dict],
                   buildings: Optional[list] = None) -> List[tuple]:
    """[((building, folder), its best passage)], best folder first, over every folder at once.
    `folders_of` takes document ids and gives {id: (building, folder)}. An empty building list holds
    nothing; None narrows nothing."""
    if buildings is not None and not buildings:
        return []
    sets = [None] if buildings is None else [[b] for b in buildings]
    lists = _candidates(query, user_id, supabase_client, sets, SWEEP_ROWS)
    folder_of = folders_of({h["document_id"] for rows in lists for h in rows})
    per_folder = collections.defaultdict(list)
    for rank in range(max(map(len, lists), default=0)):  # buildings in turn: neither goes first
        for rows in lists:
            if rank < len(rows):
                key = folder_of.get(rows[rank]["document_id"])
                if key is not None and len(per_folder[key]) < SWEEP_PER_FOLDER:
                    per_folder[key].append(dict(rows[rank], key=key))
    # Every folder's first passage before any second one: the order that stands if ranking fails.
    hits = [found[k] for k in range(SWEEP_PER_FOLDER) for found in per_folder.values() if k < len(found)]
    best = {}
    for h in _ranked(query, hits):
        best.setdefault(h["key"], h)
    return list(best.items())
