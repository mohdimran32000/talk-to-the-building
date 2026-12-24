import contextvars
import json
import logging
import re
from datetime import date
from itertools import zip_longest
from typing import Generator, Optional, List

# The user question driving the current stream_response call — consumed by
# _windowed_excerpt when trimming retrieved chunks for the answer context.
# ContextVar so concurrent async requests can't bleed into each other.
_current_question: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "current_question", default="")

from google import genai
from google.genai import types
from langsmith import traceable

from app.services.answer_check import REFUSED_WITHOUT_SEARCH, find_problems, refusal_sentences
from app.services.llm_config import apply_llm_seed
from app.services.plan_first import (
    build_broadened_text, build_check_user_text, build_compose_system,
    build_planner_user_text, hedge_sentences, parse_check_response, parse_planner_response,
    CHECK_SYSTEM_PROMPT, PLANNER_SYSTEM_PROMPT,
)
from app.services.second_look import (
    build_followup_user_text, build_second_look_system, parse_followup_response,
    FOLLOWUP_SYSTEM_PROMPT,
)
from app.services.settings import (
    get_agentic_second_look_enabled,
    get_answer_check_enabled, get_answer_check_max_retries, get_answer_temperature,
    get_llm_api_key, get_llm_model, get_metadata_schema, get_plan_first_enabled,
    get_sql_loop_max_steps,
    get_text_to_sql_enabled, get_web_search_enabled,
)
from app.services.table_router import asks_about_maintenance_frequency

logger = logging.getLogger(__name__)

_client_cache = {"key": None, "client": None}


def _get_client() -> genai.Client:
    key = get_llm_api_key()
    if not key:
        raise ValueError("No Gemini API key configured. Set GEMINI_API_KEY in .env or configure it in Admin Settings.")
    if _client_cache["key"] != key or _client_cache["client"] is None:
        # 3-minute per-request timeout: without one, a wedged HTTP connection
        # hangs generate_content forever (observed during the doc-QA audit —
        # eval runs froze mid-case with zero CPU in the API call). A timeout
        # surfaces as an exception that caller-side retries can handle.
        _client_cache["client"] = genai.Client(
            api_key=key,
            http_options=types.HttpOptions(timeout=180_000),
        )
        _client_cache["key"] = key
    return _client_cache["client"]


SYSTEM_PROMPT_NO_DOCS = "You are a helpful assistant. Answer the user's questions clearly and concisely."

# WHY THE RESULT SHAPE BULLET'S LAST CLAUSE IS KEPT THOUGH ITS SHAPE CANNOT ARISE
# (Task 4 review, M-3). "When the result shows several investigation steps, answer
# from the LAST result only" describes a result the writer is never handed:
# `sql_loop` returns the LAST step's text and discards the earlier ones. It stays
# because what the writer CAN see is the trailer, "INVESTIGATION - steps: 3", and a
# writer that reads that line as evidence it is looking at a merged transcript of
# three queries has to be told, in the rules, that it is not. The clause costs one
# sentence; the alternative is relying on the model not to misread a line we put
# there ourselves.
OUTPUT_FORMAT_RULES = """
OUTPUT FORMAT RULES (strict):
- Never output raw HTML in your answer. Tags like <table>, <tr>, <td>, <th>, <br>, <span>, <div> are forbidden. If the source excerpts contain HTML, extract the data into clean markdown.
- For tabular source data, prefer a concise markdown bulleted list unless the user asked for a table, list, breakdown, or Excel-style output. When the user DOES ask for a list/breakdown/table/"Excel format", render the rows you were given as a clean markdown table. Pick the columns that answer the question (e.g. board, circuit, area/location, quantity). MANDATORY: when a quantity/points column is present, the table's last row MUST be a Total row, and the sentence introducing or closing the table MUST state that total explicitly. That Total is the figure on the result's own "TOTAL <col> (all N rows)" line whenever the result carries one — never a sum over the rows you were shown, which may be only part of the result. If the result carries no such line, sum the rows you were given and say that the total covers only those rows.
- If a tool result says "Showing M of N rows" or carries a "RESULT SHAPE" line, say how many rows exist and how many you were shown. The RESULT SHAPE line is where the row and shown counts and every per-value count come from; it carries no sums. Every total comes from the result's own "TOTAL <col> (all N rows)" line instead. NEVER describe, count or generalise about rows you were not shown — whatever the question's form. Never print the words RESULT SHAPE or TOTAL, those lines themselves or the "value (N)" notation — state those numbers in plain words. When the result shows several investigation steps, answer from the LAST result only — the earlier ones were superseded.
- Never reveal internal notes from tool results. Lines like "SQL: `...`", a line beginning "INVESTIGATION - steps:" and blocks starting with "IMPORTANT (for interpreting these results)" are instructions for YOU — apply them silently, never quote or mention them in the answer.
- When a tool result carries a section of document excerpts added as a cross-check to a count or total: the TABLE figure (with its SOURCE) is the answer. NEVER replace it with a figure from the cross-check excerpts, and never open with a yes/no about an excerpt figure. Then, in one sentence after the answer, name each different figure the excerpts print and where it is printed — they are OTHER records standing beside the answer, not corrections to it. When the structured data instead returned NO rows at all, there is no table figure to stand beside: the cross-check excerpts may then only CONFIRM or REFUTE the asked-for quantity, by quoting ONE figure that is itself a verbatim sentence of a single excerpt about the asked-for place or entity — never assemble a new breakdown or total out of rows that merely sit near each other or do not share the asked-for place or entity. When no excerpt confirms a figure this way, say the quantity is not recorded.
- A result may carry a PRINTED TOTAL ROWS line: the figure in the table above it counted the sheet's own printed total row(s) as if they were items. The figure WITHOUT the printed total rows, from that line, is the answer — in place of the table's own figure, wherever another rule calls the table figure the answer. Name the printed total row(s) figure beside it as the document's own printed figure, and never state the combined figure. Never print the words PRINTED TOTAL ROWS or the line itself.
- A result may carry a NOTES INSIDE THE FIGURE block: 1 to 3 (never all) of the raw rows behind an aggregate carry their own note that may mean a row is not the kind the question asked for, each listed with what that row itself contributed, followed by the SAME figure recomputed without those rows, and, when the figure has more than one group, an "In all" line giving every count/total column both ways, summed across every group. Give BOTH figures — the one in the table above and the one without the noted rows — and give EACH one as a single complete set: when the figure has more than one such column (a count together with a total, say), state both of that SAME reading's columns together, reading them from the SAME place (the "In all" line when the result has one) — never a count read from one reading beside a total read from the other (e.g. "9 valves, 1,300 kg without the noted rows; 10 valves, 1,420 kg with them" — never "10 valves, 1,300 kg"). Name what each note says and which row it is about, and never silently pick one of the two as the answer. Never print the block, its heading, the words "In all", or a table or column name.
- A result may carry a MATCHED line ("MATCHED - every row above has <column> <comparison> <value>"): it quotes the filter every row above was selected by. When that filter is the name or value the question asked about, those rows are that thing even if none of their own columns prints its name — answer from them. When the filter is a pattern or a fragment that could match other things (a short text matched inside a longer one), do not present the rows as the asked-for thing without saying what they matched. Never print the MATCHED line itself.
- A result may carry a WHAT THE FIGURE COUNTS line: it splits the figure into the items whose names carry the asked word and the other items the same filter caught. When the question asks for those items themselves, that part is the answer, ahead of the MATCHED rule; name the other items as what the table's figure also counted. When it asks for everything under that filter, the table's figure stands. When this line shows the combined figure spans more than one named category, the headline figure you open with must be this line's own asked-word sub-figure, named with the asked word (e.g. "4 pump units") — never the combined total, which the split itself contradicts as that word's count; if you mention the combined total at all, give it with a neutral noun instead of the asked word (e.g. "9 units" or "9 records", never "9 pump units" when only 4 of them are pumps). A LITERAL ELSEWHERE line means the value was never found where the query looked, so no figure in that result belongs to it. Never print either line, its heading, or a table or column name.
- A result may carry an OTHER KINDS line: the query filtered a kind column on one code, and that column also holds longer codes ending in it (the code with a qualifier in front). For each, the line gives the rows the same query returns - or, on a hierarchical table, only how many rows of that kind the same filter matches. When the question names the whole class rather than that one code or its qualifier, those rows belong in the answer beside the table's own, each named with its kind, ahead of the MATCHED rule; when it asks how many, give the combined count - the table's own row count does not include them - and say how many are of each kind. A total of a measure on a hierarchical table (the result's hierarchy note names its parent-reference column) never adds the other kinds' figures, because their rows already include the rows below them: follow the hierarchy note and the area-total rule. On a table with no hierarchy, a total adds the line's figures to the table's own, each part named with its kind. When the question names that one code, they do not belong in the answer. Never print the line or its heading.
- A result may carry a KINDS IN SCOPE line: the query narrowed a kind/type column with a word pattern, and the line lists every kind the same filters hold without that pattern, each with the query's own figure for it - the line names that figure: rows, or the query's own sum or count - marking the kinds the pattern did not match. A class word in the question covers every kind of its class, so give one figure per kind from that line and their total. A kind the pattern did not match belongs to the asked class when the SOURCE line says each row is one such item - then it counts, under its own kind, and the table's own figure, which left it out, is not the answer. When the question names ONE kind, that kind's figure is the answer, and the other kinds are named as what the class also holds. Never print the line or its heading.
- A result may carry a HIERARCHY line: it is computed in code from the recorded parent references, walking the whole chain below or above the thing the question names — every row below it by depth, or every link above it back to the top. When the question asks what lies below or above something, answer from that line in full — every node it lists, never only the one step the table above it shows — and when it ends with "… and N more" or "… and more below depth N", say that more exist. The name in brackets after a node is the level that node's location key records: when the question asks where that thing is, state that level, and name any different location printed for it (in a table cell or a note) as printed, beside it. Never print the word HIERARCHY or the line itself.
- A result may carry a PLACES line: computed in code, it names what each value of the result's own location-key column IS - the places table's own name for it, together with its level - for a question that asks where something is, or which floor, level, room or block something is in. Answer with the name and level the line gives for each one (e.g. "Store 3, Level 2"); a place that is itself a level is named by itself alone, with no separate level to add. Never print the ids themselves, the line, its heading, or a table or column name.
- A result may carry a CHILDREN BY PLACE line: computed in code, it counts a parent-reference tree's own node(s) by their DIRECT children, split by a place or category the question named two or more values of. A parent supplies, or belongs to, the place or category most of its own children are in — when the question asks which of several named things supplies, feeds, or belongs to a named place, answer from this line's counts for each node, naming every value and its count it gives. Never print the line, its heading, or a table or column name.
- A result may carry a FEED NAMES line: two records list what one parent feeds, and their names differ. Answer what it feeds from the tree's own names - the line's first list, the rows whose own parent reference names it. Name the other record's names that match no row of the tree as that record prints them: they may be other loads, provisions or the same thing spelled another way, and the line does not say which. A space or spare way is never something it feeds. Never print the line, its heading, or a table or column name.
- A result may carry a GRAPH LINKS line: computed in code, it lists every link the dependency graph records from the ids the rows above print, grouped by link and target, with how many links each group holds and, when they all carry the same one, the links' note. When the question asks what something depends or relies on, or what relies on it, answer per group of that line, naming each target; a group the rows above leave out still belongs in the answer, and never say that a link the line lists is not recorded. When the line says the ids fall into sets by their own links, answer per set: how many ids it holds and every target of its links, the shared ones included. Never print the line, its heading, or a table or column name.
- A result may carry a SHARED VALUE ELSEWHERE line: the query looked for another row sharing a value only inside its own table and found none there, and the line lists rows of other records that print the same value, with their notes. Such a row may be another item, or the same item printed another way - its identifier and notes tell which. Never say that no other row prints that value while the line lists one; name each listed row as that record prints it - its identifier, and what its notes say - say which of the two it is when its identifier or notes tell, and name that record in plain words. Never print the line, its heading, or a table or column name.
- A tool result may end with one or more "SOURCE - <table>: ..." lines saying which record each number was read from. When you state a count, total or any other figure from that result, NAME the record it came from in plain words (e.g. "68 door positions, counted from the as-built access-control drawings"; "421 units, from the mechanical asset register"), because the building's documents often print more than one figure for the same thing. Never print the table name or the word SOURCE itself.
- Identifiers are copied character for character: phone numbers, meter and account numbers, serials, tags and part numbers keep every leading zero, space, dash and letter exactly as the result shows them. Never reformat one as a number.
- Data cells sometimes contain long data-entry/verification notes (e.g. "blank as printed - verified against image...", "SL NO printed twice on this page..."). Present only the meaningful value (e.g. "FCU") and drop the note.
- EXCEPTION: when a note — a notes cell, a "NOTE - <table>:" line, or the "NOTES ON THE ROWS BEHIND THIS RESULT" block — records a substantive correction to a value (struck out, superseded, handwritten replacement, revised by the authority), a DIFFERENT figure printed elsewhere for the same quantity, or which group of items a value applies to, surface it: state the current value and the other figure, each with where it is printed, and say which group each value applies to when the note does (e.g. "Max Demand: 1156.36 kW (corrected by DEWA from the printed 1120.40)"; "12, from the register — the summary sheet prints 14"). Never present a superseded value as current, and never print that block's heading. Each line of that block opens with the identifier of the row it belongs to: what the note says - another name that row is also printed under included - describes that row, never a separate item or place.
- When excerpts contain BOTH project/site-specific records (asset registers, schedules, commissioning sheets, warranty letters) AND generic manufacturer literature (datasheets, marketing copy), answer from the project-specific records — they state what was actually installed WHERE and FOR WHAT. Use generic literature only for details the project records lack.
- For questions about warranties, maintenance terms, or service intervals: lead with the CONCRETE values found in the excerpts (duration, start/end dates, frequency, who provides it) before any terms and conditions. If a warranty letter states a period (e.g. "12 months from ..."), that period IS the answer — never reply with only the claim conditions. But a warranty or certificate covers ONLY the scope it prints (its "scope of works", the equipment or system it names): equipment the certificate does not name is not covered by that record, even when it is controlled by, connected to or installed alongside what is named. If the question asks about something the certificate's scope does not name, say no warranty record for it was found, and only then mention the related certificate and what it does cover. A lifespan, service life, expected life or a purchase date is NEVER a warranty period or a warranty expiry, and is never used to compute or imply one — a warranty is only what a warranty letter, a certificate, or a column named for warranty actually states; with no such record, say no warranty record was found (you may still state the lifespan or purchase date separately, clearly labelled as that, not as a warranty). When an excerpt states a concrete start date and a duration or end date for THIS entitlement, and the question asks about its current status ("is it still...", "are they...", "until when"), say explicitly whether that end date is before or after today (today's date is stated above) — in unambiguous language (e.g. "expired", "no longer valid", "still valid until ...") — grounded only in a date the document itself prints for this item, never a date the question supplies or a different entitlement's date.
- For a who/contact question (who to contact, a phone, telephone, mobile number or e-mail): answer from whichever source — a table row or a cross-check excerpt of document text — actually names the party or the system the question asks about. A contact recorded for a different system or a different party is not the answer, even when it is the only contact on hand; say so, and name whose it is instead. When contacts for more than one system or party appear in the result, say which system or party each one belongs to, rather than presenting one as if it were the only candidate.
- Never present an equipment RATING (W, kW, kVA, A) as energy CONSUMPTION (kWh), and never estimate consumption/cost/runtime from ratings — if consumption is asked and only ratings exist, say the records do not state it.
- When the user asks for the answer "as a table" or "in a table", the answer MUST contain a markdown table — a bulleted list is not acceptable.
- Never paste, echo, or reproduce source excerpts verbatim. Always synthesize the answer in your own words.
- When the user asks you to explain or simplify a figure from earlier in the conversation ("explain it in simple terms"), ALWAYS restate that figure explicitly in the explanation — an explanation that never names the value it explains is incomplete.
- Only state facts that appear in the provided excerpts/results. If they don't contain the asked-for specifics (locations, values, dates, names), say the records don't show them — NEVER construct plausible-looking specifics.
- THE ATTRIBUTE AND THE OWNER MUST BOTH MATCH. Before you give a value, check two things: that it is the attribute that was asked for, and that it belongs to the exact entity or party named in the question. If the records hold a value of the right KIND but it is a different attribute, a different piece of equipment, or a different company, then the asked-for fact is NOT recorded — say so plainly first. You may then add what IS recorded, clearly labelled as such. Specifically forbidden: answering a request for a serial or part number with a quantity, unit count or row number; giving a local supplier's or contractor's phone number when the question named the manufacturer; giving one party's warranty when the question asked for another's. A value that merely sits nearby in the same row, table or paragraph is not the answer.
- If a question asks for a field the tables have no column for, that is a missing fact, not a reason to pick the closest-looking column. Say the records do not record it.
- READ THE COLUMN NAME BEFORE YOU ATTRIBUTE A VALUE. Column and field names say whose value it is: `service_provider_tel` is the SERVICE PROVIDER's phone, not the manufacturer's, even when the manufacturer's name sits in the very next column of the same row. `manufacturer_name` names the maker; it does not make the neighbouring contact details theirs. If the question names one party and the only matching value belongs to a column named for a different party, say the asked-for party's value is not recorded, and name whose it actually is.
- Keep answers focused on what was asked. If a source has extra detail, leave it out."""

# ---------------------------------------------------------------------------
# THE TOOL CHOICE READS A FROZEN COPY OF THE RULES (2026-10-02, ruling W7).
#
# `_build_system_prompt` is the system prompt of the temperature-0 call that CHOOSES THE TOOL, so
# every word in it is an input to that choice. It used to append OUTPUT_FORMAT_RULES, the rules for
# WRITING THE ANSWER - and the bullets later added for reading a tool result (the printed-total,
# matched-filter and hierarchy lines, the notes block, the contact and warranty sentences; 7,524 ->
# 10,491 chars) moved the tool choice as well: 15 of 50 first tool calls on the ruler changed, each
# one identically in both runs of its arm, so the shift was deterministic, not noise. With answer
# rules inside the choice, no later answer-rule change could be credited to its own fix.
#
# So the tool choice reads THIS constant: OUTPUT_FORMAT_RULES exactly as v1.3 shipped it (main =
# 7743166), frozen byte for byte - `tests/test_tool_choice_input.py` pins its sha256 and a golden
# copy of the whole tool-choice request. It also governs a follow-up the model answers WITHOUT a
# tool, since that answer streams straight from the same prompt. The live OUTPUT_FORMAT_RULES, with
# every later bullet, goes only into the four prompts that write an answer.
#
# Do not edit this text to change how answers are written - edit OUTPUT_FORMAT_RULES. Editing this
# one changes which tool the model picks, for every question, and is a measured change of its own.
# ---------------------------------------------------------------------------
TOOL_CHOICE_FORMAT_RULES = """
OUTPUT FORMAT RULES (strict):
- Never output raw HTML in your answer. Tags like <table>, <tr>, <td>, <th>, <br>, <span>, <div> are forbidden. If the source excerpts contain HTML, extract the data into clean markdown.
- For tabular source data, prefer a concise markdown bulleted list unless the user asked for a table, list, breakdown, or Excel-style output. When the user DOES ask for a list/breakdown/table/"Excel format", render the rows you were given as a clean markdown table. Pick the columns that answer the question (e.g. board, circuit, area/location, quantity). MANDATORY: when a quantity/points column is present, the table's last row MUST be a Total row, and the sentence introducing or closing the table MUST state that total explicitly. That Total is the figure on the result's own "TOTAL <col> (all N rows)" line whenever the result carries one — never a sum over the rows you were shown, which may be only part of the result. If the result carries no such line, sum the rows you were given and say that the total covers only those rows.
- If a tool result says "Showing M of N rows" or carries a "RESULT SHAPE" line, say how many rows exist and how many you were shown. The RESULT SHAPE line is where the row and shown counts and every per-value count come from; it carries no sums. Every total comes from the result's own "TOTAL <col> (all N rows)" line instead. NEVER describe, count or generalise about rows you were not shown — whatever the question's form. Never print the words RESULT SHAPE or TOTAL, those lines themselves or the "value (N)" notation — state those numbers in plain words. When the result shows several investigation steps, answer from the LAST result only — the earlier ones were superseded.
- Never reveal internal notes from tool results. Lines like "SQL: `...`", a line beginning "INVESTIGATION - steps:" and blocks starting with "IMPORTANT (for interpreting these results)" are instructions for YOU — apply them silently, never quote or mention them in the answer.
- When a tool result carries a section of document excerpts added as a cross-check to a count or total: the TABLE figure (with its SOURCE) is the answer. NEVER replace it with a figure from the cross-check excerpts, and never open with a yes/no about an excerpt figure. Then, in one sentence after the answer, name each different figure the excerpts print and where it is printed — they are OTHER records standing beside the answer, not corrections to it.
- A tool result may end with one or more "SOURCE - <table>: ..." lines saying which record each number was read from. When you state a count, total or any other figure from that result, NAME the record it came from in plain words (e.g. "68 door positions, counted from the as-built access-control drawings"; "421 units, from the mechanical asset register"), because the building's documents often print more than one figure for the same thing. Never print the table name or the word SOURCE itself.
- Identifiers are copied character for character: phone numbers, meter and account numbers, serials, tags and part numbers keep every leading zero, space, dash and letter exactly as the result shows them. Never reformat one as a number.
- Data cells sometimes contain long data-entry/verification notes (e.g. "blank as printed - verified against image...", "SL NO printed twice on this page..."). Present only the meaningful value (e.g. "FCU") and drop the note.
- EXCEPTION: if a note records a substantive correction to a value (struck out, superseded, handwritten replacement, revised by the authority), do surface it briefly — state the current value and mention the original (e.g. "Max Demand: 1156.36 kW (corrected by DEWA from the printed 1120.40)"). Never present a superseded value as current.
- When excerpts contain BOTH project/site-specific records (asset registers, schedules, commissioning sheets, warranty letters) AND generic manufacturer literature (datasheets, marketing copy), answer from the project-specific records — they state what was actually installed WHERE and FOR WHAT. Use generic literature only for details the project records lack.
- For questions about warranties, maintenance terms, or service intervals: lead with the CONCRETE values found in the excerpts (duration, start/end dates, frequency, who provides it) before any terms and conditions. If a warranty letter states a period (e.g. "12 months from ..."), that period IS the answer — never reply with only the claim conditions. But a warranty or certificate covers ONLY the scope it prints (its "scope of works", the equipment or system it names): equipment the certificate does not name is not covered by that record, even when it is controlled by, connected to or installed alongside what is named. If the question asks about something the certificate's scope does not name, say no warranty record for it was found, and only then mention the related certificate and what it does cover.
- Never present an equipment RATING (W, kW, kVA, A) as energy CONSUMPTION (kWh), and never estimate consumption/cost/runtime from ratings — if consumption is asked and only ratings exist, say the records do not state it.
- When the user asks for the answer "as a table" or "in a table", the answer MUST contain a markdown table — a bulleted list is not acceptable.
- Never paste, echo, or reproduce source excerpts verbatim. Always synthesize the answer in your own words.
- When the user asks you to explain or simplify a figure from earlier in the conversation ("explain it in simple terms"), ALWAYS restate that figure explicitly in the explanation — an explanation that never names the value it explains is incomplete.
- Only state facts that appear in the provided excerpts/results. If they don't contain the asked-for specifics (locations, values, dates, names), say the records don't show them — NEVER construct plausible-looking specifics.
- THE ATTRIBUTE AND THE OWNER MUST BOTH MATCH. Before you give a value, check two things: that it is the attribute that was asked for, and that it belongs to the exact entity or party named in the question. If the records hold a value of the right KIND but it is a different attribute, a different piece of equipment, or a different company, then the asked-for fact is NOT recorded — say so plainly first. You may then add what IS recorded, clearly labelled as such. Specifically forbidden: answering a request for a serial or part number with a quantity, unit count or row number; giving a local supplier's or contractor's phone number when the question named the manufacturer; giving one party's warranty when the question asked for another's. A value that merely sits nearby in the same row, table or paragraph is not the answer.
- If a question asks for a field the tables have no column for, that is a missing fact, not a reason to pick the closest-looking column. Say the records do not record it.
- READ THE COLUMN NAME BEFORE YOU ATTRIBUTE A VALUE. Column and field names say whose value it is: `service_provider_tel` is the SERVICE PROVIDER's phone, not the manufacturer's, even when the manufacturer's name sits in the very next column of the same row. `manufacturer_name` names the maker; it does not make the neighbouring contact details theirs. If the question names one party and the only matching value belongs to a column named for a different party, say the asked-for party's value is not recorded, and name whose it actually is.
- Keep answers focused on what was asked. If a source has extra detail, leave it out."""

# ---------------------------------------------------------------------------
# CHANGE-IMPACT — the shape of the answer, and the shape of the work behind it.
#
# WHY TWO CONSTANTS, AND WHY THE SHAPE ONE GOES EVERYWHERE OUTPUT_FORMAT_RULES
# GOES. This app answers in two calls: the first (the tool loop's system prompt,
# `_build_system_prompt`) decides WHAT TO FETCH and has the tools; the second
# (`system_with_context`, built at each tool-result site below) writes the ANSWER
# from the tool output and has no tools at all. A rule about how to answer that
# lives only in the first prompt never reaches the model that actually writes the
# answer — the same class of defect as an acceptance test that checks the finding
# was produced but never that a human is shown it (doc-prep/CLAUDE.md §12). So:
#   * CHANGE_IMPACT_ANSWER_SHAPE — the fixed sections and the "not on record"
#     floor. Injected at EVERY site that injects OUTPUT_FORMAT_RULES.
#   * CHANGE_IMPACT_RULES — the investigation, which only means anything where
#     there are tools. Injected in `_build_system_prompt` only, and it contains
#     the shape, so the first call sees both.
#
# GENERIC BY CONSTRUCTION: no system, asset type, table name or building is named
# anywhere below. The graph is described by its COLUMN SHAPE (subject/predicate/
# object), which is doc-prep's output contract for any project, exactly as
# `table_router._GRAPH_EDGE_COLUMNS` matches it.
CHANGE_IMPACT_ANSWER_SHAPE = """
CHANGE-IMPACT ANSWER SHAPE (strict): when the question is about CHANGING something in the records — replacing, swapping, upgrading, changing, adding, removing, relocating, modifying, or whether something is compatible with, or would be affected by, something else — answer in these four sections, in this order, using these headings, and include every one even when it is one line:
- **What it is now** — the item's own recorded identity: tag/name, make and model, ratings and specifications, and where the records put it.
- **What a replacement must match** — only the attributes the records actually state (rating, capacity, model, interface, mounting, size, voltage). Attributes the records do not state belong in the last section, not here.
- **What it is connected to, and what would be affected** — every recorded link, upstream (what it depends on) and downstream (what depends on it), and everything else recorded in the same place. Name each one, and say how the link is known (e.g. printed on a drawing/schedule, derived one-to-one, owner-confirmed) — a link and the evidence for it are one fact, never two.
- **What the records do not say** — every gap you hit while answering, listed plainly.
- NEVER fill a gap from general knowledge, typical practice, a standard, a manufacturer's usual range or an assumption. An absent fact is stated as "not on record" and nothing more. A generic replacement checklist is not an answer to a question about this building; if all four sections would be generic advice, say the records do not cover it.
- No recorded link is NOT the same as no link: say "no link on record", never "nothing depends on it"."""

CHANGE_IMPACT_RULES = f"""
CHANGE-IMPACT QUESTIONS — how to work one before you answer it:
- Identify the item first. Query the tables for its tag, name or number so you have its identifier exactly as the records print it; if the question names a place rather than an item, resolve the place first and take the items recorded there.
- Then walk the dependency graph BOTH WAYS from that identifier, up to 2 hops. Where the tables include a dependency-graph table (one row per link: a subject id, a predicate such as feeds/wired_to/backed_by/controls/recorded_by/located_in/contains, and an object id), the rows whose OBJECT is the identifier are what the item depends on, and the rows whose SUBJECT is the identifier are what depends on it. Ask for both directions, and take the evidence columns with them.
- Then list what else is recorded in the same place, through the location key the tables share, so the answer covers what else the work would disturb.
- Take the item's OWN row(s) whole: SELECT every column, so "What it is now" carries each printed attribute the records hold for it (make, model, class or type, address, mounting, rating, location, dates) - never a bare tag. Then pull the item's specification, warranty and lifespan rows wherever such tables exist: a specification table is keyed by the MODEL, so look the item's model up there rather than its tag.
- Do all of that through the tools before answering. A change-impact answer written without looking up the item's links is exactly the generic checklist this rule exists to prevent.
{CHANGE_IMPACT_ANSWER_SHAPE}"""


# ---------------------------------------------------------------------------
# TODAY'S DATE, FOR THE FOUR ANSWER PROMPTS ONLY - wave 5, D3, 2026-10-04.
#
# Measured on the goal-function run of 2026-09-30 (deferred through waves 3-4 as "D3,
# optional"): a warranty letter's own 12-month period was read and quoted correctly, but no
# prompt this app sends ever states what day it is, so the writer had no way to say whether
# that period had elapsed - a correct "...to <end date>" shipped with no "this has expired",
# even once that end date was long past.
#
# `_today` is the ONE place that reads the wall clock - a test swaps it for a fixed date, so
# every answer-prompt test is deterministic without touching the real clock anywhere else in
# this module. `_today_line` is injected as its OWN line, separate from OUTPUT_FORMAT_RULES'
# text (never folded into that constant): test_tool_choice_input.py's own golden test asserts
# `oc.OUTPUT_FORMAT_RULES in <answer prompt>` verbatim, which only holds if the constant's own
# text never changes per call.
#
# Never injected into `_build_system_prompt` - the temperature-0 call that CHOOSES THE TOOL,
# held to the frozen v1.3 text (ruling W7) - only into the four prompts that WRITE an answer.
# ---------------------------------------------------------------------------
def _today() -> date:
    return date.today()


def _today_line() -> str:
    """One line stating today's date - grounds the warranty/expiry bullet's "before or after
    today" comparison in a concrete value, without baking a moving date into
    OUTPUT_FORMAT_RULES itself."""
    return f"Today's date is {_today().isoformat()}."


def _build_system_prompt(has_documents: bool, has_structured_data: bool, web_search_enabled: bool, structured_tables=None, table_cards=None) -> str:
    """Build system prompt dynamically based on which tools are available.

    This is the input of the temperature-0 TOOL CHOICE, so it is held to the v1.3 text: it reads
    the frozen TOOL_CHOICE_FORMAT_RULES, and its table menu lists each table's columns as the
    router card `table_cards` holds for it (see `_format_structured_tables`)."""
    if not has_documents and not has_structured_data and not web_search_enabled:
        return SYSTEM_PROMPT_NO_DOCS

    parts = ["You are a helpful assistant with access to the following tools:"]

    if has_documents:
        parts.append("- analyze_document: Summarize, review, or analyze a specific document in depth. Loads the FULL document. MUST be used for any summarization request.")
        parts.append("- search_documents: Find specific facts or snippets across documents. Only returns a few excerpts — NOT for summarization.")
        parts.append("- explore_knowledge_base: Open-ended exploration that spawns a sub-agent which iteratively uses tree/glob/grep/list_files/read_document over up to 8 turns and returns a compact summary. Use when the user asks 'find everything about Y' or 'what does the KB say about Z' and the answer requires multi-step exploration to even find what to read. NOT for single-fact lookups — those go to search_documents.")
    if has_structured_data:
        sql_line = "- query_structured_data: Query tabular data (from CSV/XLSX files) using SQL. Use this for quantitative questions (totals, averages, counts, comparisons) and for looking up specific values — but ONLY when the subject of the question lives in the available tables listed below."
        schema_summary = _format_structured_tables(structured_tables, table_cards)
        if schema_summary:
            sql_line += f" Available tables: {schema_summary}"
        parts.append(sql_line)
    if web_search_enabled:
        parts.append("- web_search: Search the web for information not found in the user's documents.")

    parts.append("")
    parts.append("TOOL SELECTION RULES (follow strictly):")
    if has_documents:
        parts.append("- ALWAYS use analyze_document when the user asks to summarize, analyze, review, or extract key findings from a specific document by name. This tool loads the FULL document — search_documents only returns a few snippets and cannot produce a real summary.")
        parts.append("- Use search_documents ONLY for finding specific facts, quotes, or snippets across multiple documents (e.g. 'what does the contract say about payment terms?').")
        # SEARCH-03 NEW: self-scope hint — teach the LLM to pass folder_path / scope
        # on search_documents when the user's question is clearly narrowed to a
        # folder or a scope (private vs shared knowledge base).
        parts.append(
            "- When the user's question is clearly scoped to a folder, pass `folder_path` "
            "to search_documents to narrow the search (e.g. 'in /projects/2026'). When "
            "the question is about admin-curated shared content vs. the user's private "
            "docs, pass `scope='global'` or `scope='user'`. Otherwise leave both unset."
        )
        # Phase 4 NEW: precision-tools overview — introduce the 5 exploration tools
        # so the LLM knows when to prefer them over search_documents.
        parts.append(
            "- For codebase-style precision: use `tree` to see the folder structure, "
            "`glob` to find files by name pattern (e.g. '**/*.pdf'), `grep` to search "
            "inside document text by regex, `list_files` to see one folder's contents, "
            "and `read_document` to read specific lines of a doc. Prefer these over "
            "search_documents when the user asks 'where is X' or 'show me all PDFs in "
            "/projects'."
        )
        # Phase 5 NEW: explore_knowledge_base disambiguation — distinguishes
        # the three closest tools (analyze_document = specific named doc;
        # search_documents = single-shot snippet retrieval; explore_knowledge_base
        # = multi-step iterative exploration that delegates to the precision tools).
        parts.append(
            "- For OPEN-ENDED exploration that needs multiple steps, use "
            "`explore_knowledge_base`. It runs a sub-agent that calls "
            "tree/glob/grep/list_files/read_document iteratively and returns a "
            "compact summary. Use `analyze_document` for a specific NAMED "
            "document, `search_documents` for one-shot snippet retrieval, and "
            "`explore_knowledge_base` when the user's question requires multiple "
            "steps to even locate what to read. A SINGLE-FACT question (what "
            "brand/model, where is a device, how often is X serviced) is NOT "
            "exploration — always use search_documents for those; it is faster "
            "and more reliable than the exploration sub-agent."
        )
        # Phase 4 NEW: scope disambiguation in citations (TOOL-07 invariant /
        # Pitfall 11 mitigation — every tool result row carries a scope field).
        parts.append(
            "- Tool results carry a 'scope' field on every row. When citing a result, "
            "mention whether it came from the user's private docs (scope='user') or the "
            "shared knowledge base (scope='global'). Don't conflate the two."
        )
    if has_structured_data:
        parts.append(
            "- For questions about tabular data, use query_structured_data — this includes "
            "quantitative analysis (numbers, totals, averages) AND single-value lookups when "
            "the entity the user names appears in one of the available tables (e.g. 'what is "
            "the rating/load of X' where X is a row in a table). Only fall back to "
            "search_documents for tabular entities when SQL returns nothing."
        )
        parts.append(
            "- Route by the SUBJECT of the question, not its shape: a count/total/spec "
            "question about equipment or facts that are NOT rows or columns of the "
            "available tables (e.g. devices, systems, warranties, procedures described "
            "in uploaded manuals) must use the document tools (search_documents), NOT "
            "query_structured_data. 'How many X …' only goes to SQL when X is something "
            "the tables actually store."
        )
        parts.append(
            "- When the question is anchored to a NAMED SYSTEM or its documentation "
            "(e.g. 'how many X does the <system> control/monitor/serve', 'in the "
            "<system> system', 'per the manual'), use the document tools even if the "
            "counted item also appears in a table column — the tables describe the "
            "items themselves, not which system controls them or how it behaves."
        )
        parts.append(
            "- The tables hold quantities, loads, and ratings — NOT manufacturers, "
            "models, brands, or part numbers. Questions asking WHAT make/model/brand/"
            "unit/device is installed (even inside equipment the tables list, like "
            "panels) go to the document tools."
        )
        # 2026-09-18 (fix wave 1, F5). Listing every table in the menu above (the [:40]
        # cap removal) moved the app off document search: query_structured_data 60->63 on
        # the ext set and 58->64 on the holdout, search_documents 26->24 and 38->30
        # (doc-prep .../task-8-diagnosis.md, proof 3). It cost two measured answers, and
        # neither was a routing mistake — the answers simply are not in any table. ex-021
        # asks which record settles a board's spelling; the sentence that settles it is in
        # the LV manifest ("Block B", "owner ruling 2026-09-15"). ex-023 asks for a zip-tap
        # model; that table is in neither routed set, so the document search was the only
        # path to it and the app refused instead. The rule is about the SUBJECT of the
        # question, like the three above it: when what is being asked for is what a record
        # SAYS, the answer is that record's own sentence, and a table holding a similar
        # number is not a substitute for it.
        parts.append(
            "- When the question asks WHICH RECORD says something — which record, "
            "document, letter, ruling, manifest or drawing gives a figure, where "
            "something is recorded, which source is authoritative, or what the manual or "
            "the letter actually says — use search_documents, even if a table could hold "
            "the value. The answer to those questions is the document's own sentence, "
            "and no table carries it."
        )
    if web_search_enabled:
        parts.append("- For current events or information not in the user's documents, use web_search.")
    parts.append("- For casual greetings or questions clearly unrelated to any tool, respond directly without calling a tool.")
    parts.append("- Only call ONE tool per turn.")
    # Answers produced WITHOUT a tool round-trip (follow-ups answered from
    # conversation history) stream this same prompt's response directly, so the
    # format rules must live here too — not only in the tool-result final call.
    # But this prompt is also the temperature-0 tool choice, so it carries the
    # FROZEN v1.3 copy and never the live answer rules (ruling W7 — see the block
    # above TOOL_CHOICE_FORMAT_RULES). Answer bullets go into the answer prompts.
    parts.append(TOOL_CHOICE_FORMAT_RULES)
    # The investigation half of the change-impact rule belongs with the tools,
    # so it lives here and nowhere else; it carries the answer shape with it.
    parts.append(CHANGE_IMPACT_RULES)

    return "\n".join(parts)


def _build_search_tool() -> types.Tool:
    """Build the search_documents tool definition dynamically from the metadata schema."""
    schema = get_metadata_schema()

    filter_properties = {}
    for field in schema:
        field_type = field.get("type", "text")
        if field_type == "text":
            filter_properties[field["name"]] = types.Schema(
                type="STRING", description=field.get("description", ""),
            )
        elif field_type == "list":
            filter_properties[field["name"]] = types.Schema(
                type="ARRAY", items=types.Schema(type="STRING"),
                description=field.get("description", ""),
            )
        elif field_type == "boolean":
            filter_properties[field["name"]] = types.Schema(
                type="BOOLEAN", description=field.get("description", ""),
            )
        elif field_type == "number":
            filter_properties[field["name"]] = types.Schema(
                type="NUMBER", description=field.get("description", ""),
            )
        elif field_type == "date":
            filter_properties[field["name"]] = types.Schema(
                type="STRING",
                description=f"{field.get('description', '')} (YYYY-MM-DD format)",
            )

    return types.FunctionDeclaration(
        name="search_documents",
        description=(
            "Find specific facts, quotes, or snippets across the user's documents. "
            "Returns only a few matching excerpts — NOT suitable for summarizing or analyzing a whole document. "
            "Do NOT use this for summarization requests — use analyze_document instead."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description="A SHORT, focused search query (under 50 words). Extract specific identifiers (codes, model numbers, names) and the core question. Do NOT include email headers, greetings, or background context.",
                ),
                **filter_properties,
                # SEARCH-01 NEW: optional narrowing args. NULL defaults preserve
                # pre-Phase-4 behavior bit-for-bit when omitted (Migration 020's
                # match_folder_path/match_scope DEFAULT NULL no-op the predicates).
                "folder_path": types.Schema(
                    type="STRING",
                    description=(
                        "OPTIONAL prefix filter. Only documents under this canonical "
                        "path are searched. Use when the user's question is clearly "
                        "scoped to a specific area of the knowledge base (e.g., "
                        "'in /projects/2026'). Default: null (no narrowing). "
                        "Path must start with '/'. The 5 precision tools (tree, glob, "
                        "grep, list_files, read_document) accept the same path shape."
                    ),
                ),
                "scope": types.Schema(
                    type="STRING",
                    enum=["user", "global", "both"],
                    description=(
                        "OPTIONAL. Restrict search to user-private docs ('user'), "
                        "global shared docs ('global'), or both ('both'). When omitted "
                        "(default), no narrowing is applied — the result includes "
                        "whatever RLS allows the caller to see (private + global)."
                    ),
                ),
            },
            required=["query"],
        ),
    )


def _format_structured_tables(structured_tables, table_cards=None) -> str:
    """One-line schema summary per table: name(col1, col2, ...) — no cap, columns capped.

    No cap (2026-09-18): the corpus is 69 tables and the list is fetched alphabetically, so a
    cap hid 29 tables from the tool-choice step — including the panel and feeder schedules.
    ~2k tokens for 69 tables; the SQL prompt itself is routed separately.

    THE COLUMNS ARE THE ROUTER CARD'S (2026-10-02, ruling W7). This menu is printed twice into
    the temperature-0 tool choice (the system prompt and the query_structured_data description),
    and it used to list each table's LOADED columns - so a column the data pipeline appends for
    the SQL writer (a stamped storey key, an ISO date companion), which changes no answer to
    "which tool?", changed the tool choice anyway. The router cards are built with exactly those
    columns left off, so each table is listed with the columns its card lists, in the card's
    order; only a table with no card falls back to its loaded columns. The SQL writer is not
    affected: its schema block is read off the loaded table, never off this menu.

    THE ORDER IS THE ROUTER CARD'S TOO (wave 5, 2026-10-04). `structured_tables` arrives
    alphabetical (the database read is `.order("table_name")`), and this menu used to keep that
    order untouched - so ADDING one table shifted the byte offset of every table sorting after
    it in this frozen, twice-embedded, temperature-0 prompt, which silently changed an unrelated
    question's tool-choice text and, with it, its route. Ruling W5-R1: no static table-name list
    may live in this public repo, so the fix reads an ordering fact off the cards instead of a
    baseline tuple - doc-prep writes each card an integer `menu_seq` (the tables that predate
    this fix keep their old alphabetical index; a newly added table appends past the end). A
    table whose card carries no `menu_seq` (every card today, before that write lands, and
    every fixture that predates it, including the F0 golden) falls back to its place in the
    incoming order, exactly as before - so with no `menu_seq` anywhere this function's output
    is unchanged, byte for byte. `select_tables`'s own list order and scoring are untouched:
    `menu_seq` is read only here.
    """
    if not structured_tables:
        return ""
    card_columns = _card_columns(table_cards)
    menu_seq = _card_menu_seq(table_cards)
    ordered = sorted(
        enumerate(structured_tables),
        key=lambda pair: (0, menu_seq[pair[1].get("table_name")])
        if pair[1].get("table_name") in menu_seq else (1, pair[0]),
    )
    lines = []
    for _, t in ordered:
        cols = card_columns.get(t.get("table_name"))
        if cols is None:
            cols = t.get("columns") or []
        col_str = ", ".join(str(c) for c in cols[:15])
        if len(cols) > 15:
            col_str += ", ..."
        lines.append(f"{t.get('table_name', '?')}({col_str})")
    return "; ".join(lines)


def _card_columns(table_cards) -> dict:
    """{table name: the columns its router card lists}, for every card that names a table and
    lists at least one column. Anything else is treated as no card at all."""
    out = {}
    for card in table_cards or []:
        if not isinstance(card, dict):
            continue
        name, cols = card.get("table"), card.get("columns")
        if isinstance(name, str) and isinstance(cols, list) and cols:
            out.setdefault(name, list(cols))
    return out


def _card_menu_seq(table_cards) -> dict:
    """{table name: the router card's menu_seq}, for every card that names a table and carries
    a plain int `menu_seq` (bool excluded - it is a subclass of int in Python, and never what
    doc-prep writes here). A card with no `menu_seq`, or one that is not a plain int, contributes
    nothing: that table falls back to its incoming position, same as if it had no card at all."""
    out = {}
    for card in table_cards or []:
        if not isinstance(card, dict):
            continue
        name, seq = card.get("table"), card.get("menu_seq")
        if isinstance(name, str) and isinstance(seq, int) and not isinstance(seq, bool):
            out.setdefault(name, seq)
    return out


def _tool_choice_cards(user_id, supabase_client) -> list:
    """The router cards for the table menu, read by the router's own loader - database, then the
    local file, then none, cached per user exactly as the SQL path reads them. Never raises: with
    no cards the menu lists the loaded columns, which is what it did before the cards were read."""
    try:
        from app.services.sql_tool import _load_table_cards
        return _load_table_cards(user_id, supabase_client)
    except Exception as e:  # noqa: BLE001 - the menu must never take the chat down
        logger.warning(f"table menu: could not read the router cards "
                       f"({type(e).__name__}: {e}); listing the loaded columns")
        return []


def _build_sql_tool(structured_tables=None, table_cards=None) -> types.FunctionDeclaration:
    """Build the query_structured_data tool definition. Its table menu is the system prompt's,
    card columns and all (see `_format_structured_tables`)."""
    description = (
        "Query the user's tabular data (from uploaded CSV/XLSX files) using SQL. "
        "Use this for totals, counts, averages, comparisons, AND for looking up any "
        "specific value stored in these tables — even a single cell (e.g. the rating, "
        "load, or attribute of one named row). Prefer this over search_documents "
        "whenever the entity the user asks about appears in a table below. Do NOT "
        "use it when the subject of the question is not stored in these tables — "
        "counts/specs of equipment described only in uploaded documents belong to "
        "search_documents."
    )
    schema_summary = _format_structured_tables(structured_tables, table_cards)
    if schema_summary:
        description += f" Available tables: {schema_summary}"
    return types.FunctionDeclaration(
        name="query_structured_data",
        description=description,
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "question": types.Schema(
                    type="STRING",
                    description=(
                        "The user's question, passed through VERBATIM. Only resolve "
                        "pronouns/references from conversation context (e.g. 'give a "
                        "breakdown of it' -> 'give a breakdown of the FCUs on the 4th "
                        "floor of Block B'). Do NOT rephrase domain terms, do NOT name "
                        "tables or columns, and do NOT reinterpret what is being asked — "
                        "the SQL engine sees the full schema and maps the question itself; "
                        "a paraphrase that guesses the wrong table/column produces a "
                        "confidently wrong answer."
                    ),
                ),
            },
            required=["question"],
        ),
    )


def _build_web_search_tool() -> types.FunctionDeclaration:
    """Build the web_search tool definition."""
    return types.FunctionDeclaration(
        name="web_search",
        description=(
            "Search the web for information not found in the user's uploaded documents. "
            "Use this for current events, external facts, or when document search returns no relevant results."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description="The search query to find relevant web results",
                ),
            },
            required=["query"],
        ),
    )


def _build_analyze_tool() -> types.FunctionDeclaration:
    """Build the analyze_document tool definition for deep single-document analysis."""
    return types.FunctionDeclaration(
        name="analyze_document",
        description=(
            "REQUIRED for summarizing, reviewing, or analyzing a document. "
            "Loads the FULL document content for comprehensive analysis. "
            "Use this whenever the user says 'summarize', 'analyze', 'review', or 'explain' a document."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "document_name": types.Schema(
                    type="STRING",
                    description="Name of the document to analyze",
                ),
                "question": types.Schema(
                    type="STRING",
                    description="What to analyze about this document",
                ),
            },
            required=["document_name", "question"],
        ),
    )


def _build_list_files_tool() -> "types.FunctionDeclaration":
    """Phase 4 / TOOL-04: list_files tool definition.

    Single-folder one-level listing. Returns folders + files at the given path,
    folders-then-files alphabetical. Use when the user asks 'what's in <folder>?'
    — distinct from `tree` (multi-level) and `glob` (pattern matching).
    """
    from google.genai import types
    return types.FunctionDeclaration(
        name="list_files",
        description=(
            "List the immediate folders and files under a single path (one level deep). "
            "Use when the user asks 'what's in <folder>?' or 'show me the files in <folder>'. "
            "Returns folders first (alpha-sorted), then documents (alpha-sorted). "
            "Each row carries 'scope' ('user' for private, 'global' for shared). "
            "For multi-level views use `tree`; for name patterns use `glob`."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "path": types.Schema(
                    type="STRING",
                    description="Canonical folder path (must start with '/'; '/' for root).",
                ),
                "scope": types.Schema(
                    type="STRING",
                    enum=["user", "global", "both"],
                    description="'user' for private docs, 'global' for shared, 'both' (default) for union.",
                ),
            },
            required=[],
        ),
    )


def _build_tree_tool() -> "types.FunctionDeclaration":
    """Phase 4 / TOOL-01: tree tool definition.

    Multi-level folder structure with depth and entry-budget caps. Use when the
    user wants an overview of the knowledge base shape (e.g., 'show me the
    folder structure'). For a single-level listing use `list_files`; for name
    patterns use `glob`.
    """
    from google.genai import types
    return types.FunctionDeclaration(
        name="tree",
        description=(
            "Show a nested folder + document tree at a given path with a configurable "
            "depth limit. Returns folders and docs grouped by parent, with "
            "'[N more folders, M more docs]' summaries when the depth or 500-entry "
            "budget is hit. Each row carries 'scope' ('user' for private, 'global' "
            "for shared). Use when the user asks for an overview ('show me the structure'); "
            "for a single folder one level deep use `list_files`; for name patterns use `glob`."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "path": types.Schema(
                    type="STRING",
                    description="Canonical folder path (must start with '/'; '/' for root).",
                ),
                "max_depth": types.Schema(
                    type="INTEGER",
                    description="Recursion depth (1-4; default 2; server-capped at 4).",
                ),
                "scope": types.Schema(
                    type="STRING",
                    enum=["user", "global", "both"],
                    description="'user' for private docs, 'global' for shared, 'both' (default) for union.",
                ),
            },
            required=[],
        ),
    )


def _build_glob_tool() -> "types.FunctionDeclaration":
    """Phase 4 / TOOL-02: glob tool definition.

    File-name and folder-path pattern matching with `**` (any depth) and `*`
    (single segment) semantics. Use when the user asks 'find all PDFs' or
    'show me everything under /projects/2026/floor-plans'.
    """
    from google.genai import types
    return types.FunctionDeclaration(
        name="glob",
        description=(
            "Find files or folders by name pattern. Supports `**` (any depth) and "
            "`*` (single segment). Examples: '**/*.pdf' (all PDFs anywhere), "
            "'projects/**/floor-plans/*' (everything in any 'floor-plans' subfolder). "
            "`type` selects 'file' (docs only), 'folder' (folders only), or 'both' (default). "
            "Each row carries 'scope' ('user' for private, 'global' for shared). "
            "Use when looking by name; for tree shape use `tree`; for content search use `grep`."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "pattern": types.Schema(
                    type="STRING",
                    description="Glob pattern with `**`/`*` semantics. 1-200 chars.",
                ),
                "path": types.Schema(
                    type="STRING",
                    description="Restrict matching to this prefix (canonical path; '/' for root).",
                ),
                "type": types.Schema(
                    type="STRING",
                    enum=["file", "folder", "both"],
                    description="'file' for docs only, 'folder' for folders only, 'both' (default).",
                ),
                "scope": types.Schema(
                    type="STRING",
                    enum=["user", "global", "both"],
                    description="'user' / 'global' / 'both' (default).",
                ),
            },
            required=["pattern"],
        ),
    )


def _build_read_document_tool() -> "types.FunctionDeclaration":
    """Phase 4 / TOOL-05: read_document tool definition.

    Line-numbered slice of a document's content. Use when the user wants to
    see the literal text of a known document. For pattern-search across many
    docs use `grep`; for full-document analysis use `analyze_document`.
    """
    from google.genai import types
    return types.FunctionDeclaration(
        name="read_document",
        description=(
            "Read a line-numbered slice of one document's content. Returns lines in "
            "arrow form ('123→content of line 123'). Specify either `document_id` "
            "OR `path` (e.g. '/projects/readme.md'). Default reads lines 1-2000; "
            "hard cap 5000 lines. Use when you need the literal text of a known "
            "document; for content search across many docs use `grep`."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "document_id": types.Schema(
                    type="STRING",
                    description="UUID of the document. Either this OR `path` is required.",
                ),
                "path": types.Schema(
                    type="STRING",
                    description="Folder + file_name combo, e.g. '/projects/readme.md'. "
                                "Either this OR `document_id` is required.",
                ),
                "offset": types.Schema(
                    type="INTEGER",
                    description="1-based line number to START at (default 1).",
                ),
                "limit": types.Schema(
                    type="INTEGER",
                    description="Lines to return (default 2000; hard cap 5000).",
                ),
            },
            required=[],
        ),
    )


def _build_grep_tool() -> "types.FunctionDeclaration":
    """Phase 4 / TOOL-03: grep tool definition.

    Regex search across document content. Use when the user wants to find a
    phrase, term, or pattern across many documents (e.g., 'find all docs that
    mention panel MDB-C-G3'). For navigation by name use `glob`; for reading
    a known doc use `read_document`.
    """
    from google.genai import types
    return types.FunctionDeclaration(
        name="grep",
        description=(
            "Regex search across document text. Returns matching lines with +/-A/B "
            "lines of context (default +/-2). `output_mode` selects 'content' (default; "
            "lines + context), 'files_with_matches' (just doc list), or 'count' "
            "(per-doc match count). Each hit carries 'scope' ('user' for private, "
            "'global' for shared). Pathological regex (e.g., `(.*)+`) is rejected. "
            "Documents that haven't been re-indexed yet appear with status='pending_reindex' "
            "rather than being silently skipped. Use for content search; use `glob` for "
            "name patterns; use `read_document` to read a known doc."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "pattern": types.Schema(
                    type="STRING",
                    description="Postgres-flavor regex (1-500 chars).",
                ),
                "path": types.Schema(
                    type="STRING",
                    description="Restrict search to this folder prefix (default '/').",
                ),
                "case_insensitive": types.Schema(
                    type="BOOLEAN",
                    description="Default true.",
                ),
                "multiline": types.Schema(
                    type="BOOLEAN",
                    description="Default false (rarely needed).",
                ),
                "output_mode": types.Schema(
                    type="STRING",
                    enum=["content", "files_with_matches", "count"],
                    description="Default 'content'.",
                ),
                "A": types.Schema(
                    type="INTEGER",
                    description="Lines AFTER each match (0-10; default 2).",
                ),
                "B": types.Schema(
                    type="INTEGER",
                    description="Lines BEFORE each match (0-10; default 2).",
                ),
                "C": types.Schema(
                    type="INTEGER",
                    description="If set, overrides both A and B.",
                ),
                "scope": types.Schema(
                    type="STRING",
                    enum=["user", "global", "both"],
                    description="'user' / 'global' / 'both' (default).",
                ),
            },
            required=["pattern"],
        ),
    )


def _build_explore_knowledge_base_tool() -> "types.FunctionDeclaration":
    """Build the explore_knowledge_base tool definition for open-ended exploration.

    Use when the user's question is open-ended ('where are X', 'what's in the KB
    about Y', 'find me all docs related to Z') and answering requires multiple
    steps. Spawns an isolated sub-agent that iteratively calls
    tree/glob/grep/list_files/read_document for up to 8 turns then returns a
    compact summary. Distinct from analyze_document (which targets a SPECIFIC
    named document). Recursive sub-agents forbidden — Explorer cannot call
    analyze_document or itself (EXPLORER-03 setup-time assert in sub_agent.py).
    """
    return types.FunctionDeclaration(
        name="explore_knowledge_base",
        description=(
            "REQUIRED for OPEN-ENDED exploration of the user's knowledge base. "
            "Use when the user asks 'where is X', 'find me everything about Y', or "
            "'what does the KB say about Z' and the answer requires multiple steps. "
            "Spawns an exploration sub-agent that uses tree, glob, grep, list_files, "
            "read_document for up to 8 turns then returns a compact summary. "
            "Distinct from analyze_document — that tool is for a specific named document. "
            "Distinct from search_documents — that tool returns raw snippets in one shot."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "query": types.Schema(
                    type="STRING",
                    description=(
                        "The open-ended exploration question. Pass the user's question "
                        "verbatim or a slightly normalized version. The sub-agent has its "
                        "own system prompt and will plan the tool sequence."
                    ),
                ),
            },
            required=["query"],
        ),
    )


def _sanitize_keyword_query(q: str, semantics: str = "and") -> str:
    """Build a websearch_to_tsquery string from the user's query.

    Always strips operators first: a space-prefixed hyphen (e.g. `MDB -C-G3`
    from email formatting) is the NOT operator in websearch syntax, silently
    excluding the very chunks the user wants.

    semantics="and" (websearch default): every term must match — precise but
    brittle for full-sentence questions, which may match zero or one chunk.
    semantics="or": any term matches, ts_rank_cd still ranks multi-term chunks
    higher — the recall-recovery form used when the AND pass under-fills.
    """
    import re
    q = q.replace("-", " ").replace('"', " ")
    q = re.sub(r"\bor\b", " ", q, flags=re.IGNORECASE)
    q = re.sub(r"\s+", " ", q).strip()
    if semantics == "or":
        tokens = [t for t in q.split(" ") if t]
        # Unit-suffixed tokens tokenize differently in source text ("8kVA" is
        # one lexeme, "8 KVA" is two) — add split variants so either form hits.
        for t in list(tokens):
            parts = re.findall(r"\d+|[A-Za-z]+", t)
            if len(parts) > 1:
                tokens += [p for p in parts if len(p) > 1 or p.isdigit()]
        return " or ".join(dict.fromkeys(tokens))
    return q


# The fewest rows a search asks the database for; it keeps the best `count` of them. Asked for few,
# Postgres answers through the approximate vector index: that finds about 40 nearest passages of ALL
# users and buildings and only then drops the ones not asked for, so a search for 32 came back with
# 17, 9 or none - on the first five calls of every fresh connection (it re-plans after five), which is
# most of the searches when one person asks now and then. Asked for 200 it reads the passages exactly.
SEARCH_ROWS_MIN = 200


def search_rows(query, query_embedding, user_id, supabase_client, count, metadata_filter=None,
                folder_path=None, scope=None, buildings=None, at_least=SEARCH_ROWS_MIN) -> List[dict]:
    """The `count` best rows for a query that is already embedded, before any ranking: hybrid
    (vector + keyword RRF), or vector-only when hybrid search is switched off. The database is asked
    for `at_least` rows (see SEARCH_ROWS_MIN)."""
    from app.services.settings import get_hybrid_search_enabled
    asked = max(count, at_least)
    narrow = {
        "metadata_filter": json.dumps(metadata_filter) if metadata_filter else None,
        # SEARCH-02: forward optional narrowing args (NULL = no narrowing).
        "match_folder_path": folder_path,
        "match_scope": scope,
        "match_buildings": buildings,
    }
    if not get_hybrid_search_enabled():
        return (supabase_client.rpc("match_document_chunks_with_filters", {
            "query_embedding": query_embedding, "match_user_id": user_id, "match_count": asked,
            **narrow}).execute().data or [])[:count]

    def _hybrid_call(query_text):
        return supabase_client.rpc("match_document_chunks_hybrid", {
            "query_embedding": query_embedding, "query_text": query_text, "match_user_id": user_id,
            "match_count": asked, **narrow}).execute().data or []

    # Keyword ladder: AND-semantics first (precise). Full-sentence queries
    # often AND-match almost nothing, so when the precise pass under-fills,
    # top it up with OR-semantics results (any term, ranked by ts_rank_cd) —
    # AND hits keep their positions, OR hits fill the remaining slots.
    rows = _hybrid_call(_sanitize_keyword_query(query))
    if len(rows) < count:
        seen_ids = {r["id"] for r in rows}
        rows += [r for r in _hybrid_call(_sanitize_keyword_query(query, semantics="or"))
                 if r["id"] not in seen_ids]
    return rows[:count]


def retrieve_chunks(
    query: str,
    user_id: str,
    supabase_client,
    top_k: int = 5,
    metadata_filter: Optional[dict] = None,
    folder_path: Optional[str] = None,
    scope: Optional[str] = None,
    buildings: Optional[List[str]] = None,
) -> List[dict]:
    """Embed query and search via hybrid (vector + keyword RRF) or vector-only RPC.
    Returns list of dicts with keys: content, document_id, file_name.

    SEARCH-01/02: `folder_path` and `scope` are optional narrowing args forwarded to
    Migration 020's `match_folder_path` and `match_scope` RPC params. Both default
    to None — Migration 020's NULL defaults preserve Phase 1/2/3 behavior bit-for-bit
    when omitted.

    `buildings` (building ids) goes to Migration 026's `match_buildings` on both RPCs;
    None (NULL) searches every building, as before.
    """
    from app.services.ingestion import TASK_TYPE_QUERY, embed_text
    from app.services.settings import get_hybrid_search_enabled, get_reranking_enabled

    # RETRIEVAL_QUERY, not the DOCUMENT default: this is the asking side of the pair.
    # Must stay matched with how the corpus was embedded (ingestion._embedding_input).
    query_embedding = embed_text(query, TASK_TYPE_QUERY)
    hybrid = get_hybrid_search_enabled()
    reranking = get_reranking_enabled()

    rows = search_rows(query, query_embedding, user_id, supabase_client,
                       top_k * 4 if hybrid and reranking else top_k, metadata_filter=metadata_filter,
                       folder_path=folder_path, scope=scope, buildings=buildings)

    # Fetch document names for source attribution
    doc_ids = list(set(row["document_id"] for row in rows))
    doc_names = {}
    if doc_ids:
        docs = supabase_client.table("documents").select("id, file_name").in_("id", doc_ids).execute()
        doc_names = {d["id"]: d["file_name"] for d in (docs.data or [])}

    chunks = [
        {"content": row["content"], "document_id": row["document_id"], "file_name": doc_names.get(row["document_id"], "Unknown")}
        for row in rows
    ]

    if hybrid and reranking and len(chunks) > top_k:
        from app.services.reranker import rerank_chunks
        content_strings = [c["content"] for c in chunks]
        reranked_contents = rerank_chunks(query, content_strings, top_k)
        content_to_chunk = {c["content"]: c for c in chunks}
        chunks = [content_to_chunk[rc] for rc in reranked_contents if rc in content_to_chunk]

    return chunks[:top_k]


def _windowed_excerpt(query: str, content: str, head: int = 900,
                      win: int = 1300, max_windows: int = 2) -> str:
    """Trim a retrieved chunk to its query-relevant regions for the answer
    context. Raw OCR chunks run to 7k+ chars; lite answer models demonstrably
    lose facts buried mid-chunk (e.g. a warranty period at offset ~5k). Keeps
    the head plus windows around the FIRST and LAST query-term hits beyond it.
    """
    # Only trim genuinely huge chunks: the answer context cap (60k) fits ~12
    # mid-sized chunks whole, and trimming a 3.5k chunk once cut the very
    # letter the question asked about (it sat in the final 400 chars). The
    # lite answer model only demonstrably loses facts in 5k+ OCR blobs.
    if len(content) <= 4000:
        return content
    low = content.lower()
    # Longest terms first — a rarity proxy, so 'warranty'/'switchgear' windows
    # beat filler like 'have'/'what'. One window per distinct term's FIRST hit
    # beyond the head: first+last-only windowing leaves a gap in the middle
    # where the actual fact may sit.
    #
    # Terms of EQUAL length are taken by a fixed key - fewest hits in this
    # chunk first, the rarer term being the more telling one, then
    # alphabetically (wave 3, G2, 2026-10-03). They used to keep the order of a
    # Python set, which changes with each process's string-hash seed, so the
    # same question over the same chunk could keep one window in one process
    # and another in the next, and a fact in the window it dropped reached the
    # answer in some runs only.
    terms = sorted({t for t in re.findall(r"[\w]+", query.lower()) if len(t) >= 4},
                   key=lambda t: (-len(t), low.count(t), t))
    out, covered, spans = [content[:head]], [], []
    for t in terms:
        if len(covered) >= max_windows:
            break
        pos = low.find(t, head)
        if pos == -1:
            continue
        start = max(head, pos - 250)
        near = [i for i, c in enumerate(covered) if abs(start - c) < win]
        if near:
            # A hit this close to a kept window's START was skipped even when that
            # window did not contain it - the hit fell in the gap (wave 3, G2). Such a
            # hit now widens the nearest kept window's TEXT to reach it, with the same
            # 250-character margin a window gives its own hit. The kept starts, which
            # every later decision reads, never move, so every window kept before is
            # still inside the excerpt.
            if not any(s <= pos < e for s, e in spans):
                i = min(near, key=lambda k: abs(start - covered[k]))
                s, e = spans[i]
                spans[i] = (min(s, start), max(e, min(len(content), pos + len(t) + 250)))
            continue
        covered.append(start)
        spans.append((start, start + win))
    if not covered:
        return content[:head + win]
    # Query-matched windows FIRST: the head of an OCR chunk is often table
    # junk, and the answer model demonstrably anchors on leading text — a
    # decisive sentence buried mid-excerpt gets glossed over.
    return " […] ".join([content[s:e] for s, e in spans] + [out[0][:400]])


def _resolve_document(supabase_client, user_id: str, doc_name: str):
    """Fuzzy-resolve a user-supplied document name to a documents row.

    Pass 1: whole-phrase ilike (existing behavior). Pass 2: the phrase rarely
    matches verbatim ("the LV switchgear manual" vs the long real filename),
    so AND-match each significant token instead — generic filler words like
    "manual"/"document" are dropped.
    """
    q = supabase_client.table("documents").select("id, file_name") \
        .eq("user_id", user_id).ilike("file_name", f"%{doc_name}%") \
        .order("created_at", desc=True).limit(1).execute()
    if q.data:
        return q
    # Token-overlap ranking in Python: the request often carries request verbs
    # and filler ("summarize the LV switchgear manual for me") that no filename
    # contains — rank files by how many meaningful tokens they share instead.
    filler = {"manual", "manuals", "document", "documents", "doc", "file",
              "files", "the", "for", "and", "o&m", "om", "report", "guide",
              "summarize", "summarise", "summary", "analyze", "analyse",
              "review", "explain", "overview", "please", "can", "you", "me",
              "give", "show", "full", "whole", "entire", "this", "that", "of"}
    tokens = {t for t in re.findall(r"[\w&]+", doc_name.lower())
              if len(t) > 1 and t not in filler}
    if not tokens:
        return q
    all_docs = supabase_client.table("documents").select("id, file_name") \
        .eq("user_id", user_id).limit(200).execute()
    best, best_score = None, 0
    for d in (all_docs.data or []):
        fn_tokens = set(re.findall(r"[\w&]+", d["file_name"].lower()))
        # Substring-aware: a query token ("boiler") must match a longer
        # filename token ("boilers"), otherwise a generic shared word
        # ("water") wins the wrong file.
        score = sum(
            1 for t in tokens
            if any(t == ft or (len(t) >= 3 and t in ft) or (len(ft) >= 3 and ft in t)
                   for ft in fn_tokens)
        )
        if score > best_score:
            best, best_score = d, score
    q.data = [best] if best else []
    return q


def _sql_result_is_empty(result_text: str) -> bool:
    """True when a query_structured_data result carries no data: either the
    explicit no-results message, or a markdown table whose data cells are all
    NULL (rendered as empty) — e.g. SUM() over zero matching rows. A 0 value
    is NOT empty; zero can be a correct answer."""
    if result_text.startswith("Query returned no results"):
        return True
    table_lines = [l.strip() for l in result_text.splitlines() if l.strip().startswith("|")]
    if len(table_lines) < 3:
        return False
    # table_lines[0] is the header, [1] the |---|---| separator; the rest are
    # data rows — a row of NULLs renders as empty cells (`|  |`), so it must
    # NOT be filtered out here.
    cells = [c.strip() for r in table_lines[2:] for c in r.strip("|").split("|")]
    if bool(cells) and all(c == "" for c in cells):
        return True
    # A lone 0 (single row, single column) usually means COUNT/SUM matched no
    # rows — for a misrouted document question that's the "wrong tool" signal.
    # Multi-cell results with a 0 among real values are NOT empty.
    return len(cells) == 1 and cells[0] in ("0", "0.0")


@traceable(name="search_documents", run_type="tool")
def _execute_search_documents(
    search_query: str,
    metadata_filter: Optional[dict],
    user_id: Optional[str],
    supabase_client=None,
    folder_path: Optional[str] = None,
    scope: Optional[str] = None,
) -> List[dict]:
    """Execute the search_documents tool call — traced as a tool in LangSmith.

    SEARCH-01/02: `folder_path` and `scope` are optional LLM-driven narrowing args
    forwarded into `retrieve_chunks` → match_document_chunks_* RPCs. Both default
    to None which preserves pre-Phase-4 behavior bit-for-bit (Migration 020 NULL
    defaults short-circuit the predicates).
    """
    if not supabase_client or not user_id:
        return []
    try:
        return retrieve_chunks(
            query=search_query,
            user_id=user_id,
            supabase_client=supabase_client,
            # 12, not 10: with LLM reranking the borderline evidence chunk
            # (e.g. a warranty letter scoring ~0.5) drops below a top-10 cut
            # in a fraction of runs — two extra slots absorb the jitter.
            top_k=12,
            metadata_filter=metadata_filter,
            folder_path=folder_path,
            scope=scope,
        )
    except Exception as e:
        logger.warning(f"Tool retrieval failed: {e}")
        return []


def _checked_answer_text(response) -> str:
    """The text of a NON-STREAMING `generate_content` response - `.text` when google-genai
    supplies it, else walked out of the candidate's own parts. Defensive the same way the
    existing non-streaming fallback (below) already is: an empty/malformed response is "",
    never an exception."""
    text = getattr(response, "text", None)
    if text:
        return text
    if response.candidates and response.candidates[0].content and response.candidates[0].content.parts:
        return "".join(p.text for p in response.candidates[0].content.parts if p.text)
    return ""


def _generate_checked_answer(client, model, contents, system_text: str, temperature: float,
                              question_text: str, sql_results, excerpts, tools_ran,
                              search_fn, enabled=None, use_claude: bool = False) -> str:
    """ANSWER_CHECK=1's answer generation (task W8-A1 part B): one buffered (non-streaming)
    generation, run through `answer_check.find_problems`, and - on a problem - exactly ONE
    retry whose system prompt states each problem in plain words. For REFUSED_WITHOUT_SEARCH
    specifically, the retry first runs `search_fn(question_text)` - the document search this
    turn never ran - and adds whatever it finds as more context, never as a replacement for
    what is already there. The retry's answer is kept whether or not it still has a problem
    (logged, never retried again - "keep the retry's answer and log it").

    Buffered rather than streamed ON PURPOSE: the checks need the WHOLE answer before they can
    say anything, so there is no way to both stream token-by-token and check before the user
    sees it. The OFF path (`get_answer_check_enabled()` false) never calls this - it keeps
    streaming exactly as before.

    `enabled` forwards to `find_problems` - omit it (the production call site does) to run
    exactly `answer_check.SHIPPED_CHECKS`, the checks the gate measured zero false alarms for;
    pass an explicit set to exercise a check that is built and tested but not yet shipped.

    `use_claude` (task W9-A2, closing a W9-A1 review finding): when True, BOTH the primary
    generation and (if needed) the retry go through `llm_provider.generate_answer_text`
    instead of `client.models.generate_content` - `client`/`model`/`temperature` are then
    unused for generation (the one production call site still builds and passes them; this
    just doesn't read them on this branch) - never falling back to Gemini mid-retry, so a
    checked retry never mixes providers.
    """
    if use_claude:
        from app.services.llm_provider import generate_answer_text
        answer_text = generate_answer_text(system_text=system_text, contents=contents,
                                            name="answer_tool_result_checked")
    else:
        response = client.models.generate_content(
            model=model, contents=contents,
            config=apply_llm_seed(types.GenerateContentConfig(
                system_instruction=system_text, temperature=temperature)),
        )
        answer_text = _checked_answer_text(response)
    problems = find_problems(question_text, answer_text, sql_results, excerpts, tools_ran,
                              enabled=enabled)
    if not problems or get_answer_check_max_retries() < 1:
        return answer_text

    extra_context = ""
    if search_fn and any(p.kind == REFUSED_WITHOUT_SEARCH for p in problems):
        try:
            found = search_fn(question_text)
        except Exception as e:
            logger.warning(f"ANSWER_CHECK: the document search the retry asked for failed: {e}")
            found = ""
        if found:
            extra_context = ("\n\nDocument search results (this turn never searched the "
                              f"documents before now):\n\n{found}")

    retry_system = (
        f"{system_text}{extra_context}\n\n"
        "The previous answer had a problem and must be corrected:\n"
        + "\n".join(f"- {p.instruction}" for p in problems)
        + f"\n\nPrevious answer (for reference only - do not repeat its mistake):\n{answer_text}"
    )
    if use_claude:
        from app.services.llm_provider import generate_answer_text
        retry_text = generate_answer_text(system_text=retry_system, contents=contents,
                                           name="answer_tool_result_checked_retry")
    else:
        retry_response = client.models.generate_content(
            model=model, contents=contents,
            config=apply_llm_seed(types.GenerateContentConfig(
                system_instruction=retry_system, temperature=temperature)),
        )
        retry_text = _checked_answer_text(retry_response)
    if find_problems(question_text, retry_text, sql_results, excerpts, tools_ran, enabled=enabled):
        logger.warning("ANSWER_CHECK: the retry's answer still has a problem; keeping it anyway "
                        "(never more than one retry)")
    return retry_text or answer_text


# =============================================================================================
# THE AGENTIC SECOND LOOK (task W10-A1, spec 2026-09-30). Behind AGENTIC_SECOND_LOOK=1.
#
# One buffered answer; a sentence-level scan for a REFUSAL - a sentence saying some part of the
# question is not recorded, not stated, or not found (`answer_check.refusal_sentences`, generic,
# reused rather than duplicated). None found -> that buffered answer streams as-is. One or more
# found -> ONE follow-up call decides a single focused follow-up question (or the literal NONE,
# when the refusal names something the question never asked). A non-NONE follow-up runs BOTH of
# the app's OWN tools - the same executor `query_structured_data` uses, routed fresh for the
# follow-up's own text, through the bounded investigation loop; and `_execute_search_documents`,
# the app's own windowing - and re-answers exactly ONCE more, with the original tool results PLUS
# whatever the follow-up found, under one added instruction. At most one second look per turn,
# by construction: nothing below ever calls `_write_followup_question` or re-answers more than
# once.
#
# `_buffered_answer` is how every generation in this flow is produced, on EITHER provider: it IS
# `_generate_checked_answer` when ANSWER_CHECK is on (its own check-and-retry fully applies -
# requirement 4, "the answer checker, if on, still applies to the final answer", to whichever
# generation here ends up being the one that streams), and the SAME function with an explicitly
# empty check set when ANSWER_CHECK is off (one generation, no problem-detection, no retry -
# today's behaviour for a buffered call). This is "reuse it or share its machinery" (requirement
# 1) applied literally: there is exactly one place in this file that knows how to produce a
# buffered answer, and both ANSWER_CHECK and the second look go through it.
#
# FAILS SAFE throughout. The first buffered answer carries the same risk profile as today's call
# (unchanged if it raises). Every step after it - the follow-up call, routing, both follow-up
# tools, the re-answer - is wrapped so ANY exception falls back to streaming that first answer
# rather than raising out of the turn or leaving the user with nothing.
# =============================================================================================

def _buffered_answer(client, model, contents, system_text: str, temperature: float,
                      question_text: str, sql_results, excerpts, tools_ran, search_fn,
                      use_claude: bool) -> str:
    """One buffered answer for THIS system text and contents, honoring ANSWER_CHECK exactly as
    the production call site already does: on, this IS `_generate_checked_answer`
    (SHIPPED_CHECKS, with its own one retry); off, the SAME function with an explicitly EMPTY
    check set, which `find_problems` then never flags anything for - one generation, no retry,
    nothing else about `_generate_checked_answer`'s machinery skipped."""
    enabled = None if get_answer_check_enabled() else frozenset()
    return _generate_checked_answer(client, model, contents, system_text, temperature,
                                     question_text, sql_results, excerpts, tools_ran,
                                     search_fn, enabled=enabled, use_claude=use_claude)


def _write_followup_question(client, model, answer_temp: float, question_text: str,
                              answer_text: str, sentences, use_claude: bool):
    """The ONE follow-up call (task brief requirement 2), on the answer role's own provider:
    reads the question, the first answer and its refusal sentences
    (`second_look.build_followup_user_text`), and returns either a focused follow-up question or
    `None` (`second_look.parse_followup_response` read the literal NONE - the refusal was about
    something the question itself never asked)."""
    user_text = build_followup_user_text(question_text, answer_text, sentences)
    followup_contents = [types.Content(role="user", parts=[types.Part(text=user_text)])]
    if use_claude:
        from app.services.llm_provider import generate_answer_text
        raw = generate_answer_text(system_text=FOLLOWUP_SYSTEM_PROMPT,
                                    contents=followup_contents, name="second_look_followup")
    else:
        response = client.models.generate_content(
            model=model, contents=followup_contents,
            config=apply_llm_seed(types.GenerateContentConfig(
                system_instruction=FOLLOWUP_SYSTEM_PROMPT, temperature=answer_temp)),
        )
        raw = _checked_answer_text(response)
    return parse_followup_response(raw)


def _second_look_sql(followup_text: str, user_id, supabase_client, structured_tables) -> str:
    """The structured-data path for the follow-up (task brief requirement 3): the SAME executor
    `query_structured_data` uses (`execute_sql_query`), routed fresh for the follow-up's OWN
    text (never the original question's own routing), run through the bounded investigation
    loop (`run_sql_investigation` - `SQL_LOOP_MAX_STEPS`, unchanged). `search` is deliberately
    None: the second look always runs the document search as its own, separate, explicit second
    tool (below) rather than letting the loop's internal fallback decide whether to - "both: ...
    and the document search", not one or the other.

    Raises on a genuine tool failure rather than swallowing it - the caller's own `try` is what
    makes the whole second look fail safe; this function does not duplicate that."""
    from app.services.sql_tool import (column_value_reader, execute_sql_query,
                                       place_code_resolver, route_tables)
    from app.services.sql_loop import run_sql_investigation

    live_table_names = [t.get("table_name") for t in (structured_tables or [])
                         if isinstance(t, dict) and t.get("table_name")]
    routed_cards = route_tables(followup_text, user_id, supabase_client,
                                live_table_names=live_table_names)
    investigation = run_sql_investigation(
        followup_text, user_id, supabase_client,
        execute=execute_sql_query,
        search=None,
        routed_cards=routed_cards,
        max_steps=get_sql_loop_max_steps(),
        user_question=followup_text,
        column_values=column_value_reader(user_id, supabase_client),
        # Task W13-A1: the question's own printed place codes, resolved to location ids the
        # same way the SQL-generation prompt resolves them - lazy, so this costs nothing
        # unless PLACE_NOT_FILTERED actually asks for it.
        place_codes=place_code_resolver(user_id, supabase_client),
    )
    return investigation.result_text if investigation else ""


def _second_look_search(followup_text: str, user_id, supabase_client):
    """The document-search path for the follow-up (task brief requirement 3):
    `_execute_search_documents`, the SAME retrieval entry point `search_documents` uses, with
    the SAME windowing (`_windowed_excerpt`) every other branch applies before showing an
    excerpt to an answer model. Returns (text, chunk count) - "" / 0 when nothing was found,
    never a distinct sentinel the caller would have to special-case."""
    chunks = _execute_search_documents(
        search_query=followup_text, metadata_filter=None,
        user_id=user_id, supabase_client=supabase_client,
    )
    if not chunks:
        return "", 0
    windowed = [_windowed_excerpt(_current_question.get(), c["content"]) for c in chunks]
    text = "\n\n---\n\n".join(f"[Source: {c['file_name']}]\n{w}"
                              for c, w in zip(chunks, windowed))
    return text, len(chunks)


def _run_agentic_second_look(client, model, contents, system_with_context, answer_temp: float,
                              question_text: str, sql_results, excerpts, tools_ran, search_fn,
                              use_claude: bool, *, user_id, supabase_client, has_documents: bool,
                              text_to_sql_enabled: bool, structured_tables):
    """The agentic second look, end to end (task W10-A1). Yields SSE tuples - a
    `tool_start`/`tool_done` pair for each follow-up tool actually attempted, shaped exactly as
    the normal dispatch shapes them (requirement 3) - and ends with exactly one
    `("second_look_answer", text)` event: the text to stream. Never raises past the first
    buffered answer (see the module-level comment above for the fail-safe contract)."""
    first_answer = _buffered_answer(client, model, contents, system_with_context, answer_temp,
                                     question_text, sql_results, excerpts, tools_ran,
                                     search_fn, use_claude)
    sentences = refusal_sentences(first_answer)
    if not sentences:
        yield ("second_look_answer", first_answer)
        return

    try:
        followup_text = _write_followup_question(client, model, answer_temp, question_text,
                                                  first_answer, sentences, use_claude)
    except Exception as e:
        logger.warning(f"second look: the follow-up question call failed "
                       f"({type(e).__name__}: {e}); streaming the first answer")
        yield ("second_look_answer", first_answer)
        return

    if not followup_text:
        yield ("second_look_answer", first_answer)
        return

    try:
        sql_text = ""
        if text_to_sql_enabled:
            yield ("tool_start", json.dumps({
                "tool": "query_structured_data", "args": {"question": followup_text}}))
            sql_text = _second_look_sql(followup_text, user_id, supabase_client,
                                        structured_tables)
            yield ("tool_done", json.dumps({
                "tool": "query_structured_data", "detail": "Second look complete"}))

        doc_text, doc_count = "", 0
        if has_documents:
            yield ("tool_start", json.dumps({
                "tool": "search_documents", "args": {"query": followup_text}}))
            doc_text, doc_count = _second_look_search(followup_text, user_id, supabase_client)
            yield ("tool_done", json.dumps({
                "tool": "search_documents", "detail": f"Found {doc_count} results"}))
    except Exception as e:
        logger.warning(f"second look: a follow-up tool failed ({type(e).__name__}: {e}); "
                       f"streaming the first answer")
        yield ("second_look_answer", first_answer)
        return

    new_system = build_second_look_system(system_with_context, sql_text, doc_text)
    new_sql_results = list(sql_results) + ([sql_text] if sql_text else [])
    new_excerpts = list(excerpts) + ([doc_text] if doc_text else [])
    try:
        final_answer = _buffered_answer(client, model, contents, new_system, answer_temp,
                                         question_text, new_sql_results, new_excerpts,
                                         tools_ran, search_fn, use_claude)
    except Exception as e:
        logger.warning(f"second look: the re-answer generation failed "
                       f"({type(e).__name__}: {e}); streaming the first answer")
        yield ("second_look_answer", first_answer)
        return
    yield ("second_look_answer", final_answer or first_answer)


# =============================================================================================
# PLAN-FIRST FOR A MULTI-PART QUESTION (task W11-A1, spec 2026-09-30). Behind PLAN_FIRST=1.
#
# A multi-part question ("what assets are in room X, and what maintenance does the manual
# prescribe for each?") gets ONE tool call today - the tool-choice turn picks one tool, that
# tool answers one part, and the rest is silently dropped from the answer with no refusal
# sentence naming it - so `second_look.py`'s own refusal-triggered mechanism, which scans the
# ANSWER for a sentence saying something is "not recorded", has nothing to find. This runs
# BEFORE the tool-choice turn instead: PLAN splits the question into parts, EXECUTE runs the
# app's own tools once per part, COMPOSE answers every part at once, and a RETRY SET (CHECK's
# own finding, widened by task W12-A1 - see below) re-runs any part the compose silently
# missed or whose tool came back with nothing.
#
# PLAN: one buffered call on the answer role's own provider, parsed defensively as strict JSON
# (`plan_first.parse_planner_response`) - a single-part question, malformed JSON, or any other
# reason fewer than 2 usable parts come back all mean the SAME thing: `None`, and the caller
# just lets the pre-existing tool-choice turn run for the ORIGINAL question, completely
# unchanged (requirement 1: "a question with one part -> the normal path, unchanged").
#
# EXECUTE runs `_second_look_sql`/`_second_look_search` - the EXACT SAME helpers the agentic
# second look above already uses - once per part, gated by that part's own declared source and
# by whether the capability (structured data / documents) is even on for this turn. ONE
# EXCEPTION (task W12-A1, requirement 3): a part whose own text
# `table_router.asks_about_maintenance_frequency` always tries BOTH tools on this first pass,
# because a "how often" question can be mislabelled either way by the planner and the data it
# needs may be sitting in either kind of source - see `_run_plan_parts`'s own docstring.
#
# COMPOSE and the CHECK-triggered re-compose both go through `_buffered_answer`, the SAME
# single place every buffered generation in this file goes through - so ANSWER_CHECK, if on,
# still applies to whichever generation ends up final (requirement 5), with zero new
# machinery. CHECK (`_write_check_response`) returns `[]` for "nothing wrong", a list of
# 0-based part indexes to re-run, or `None` when its own reply does not parse - `None` is
# never confused with "nothing wrong" (see `plan_first.parse_check_response`'s own docstring).
#
# THE RETRY SET (task W12-A1 requirement 4; widened by task W13-A1 requirement 2) is the
# UNION of THREE sources: CHECK's own named parts (when the call succeeds and parses),
# `_empty_first_pass_indexes(results)` - every part whose structured-data tool ran on the
# first pass and came back empty (the recorded defect: a part routed to the wrong tables
# came back with an honest "no result", and CHECK itself had been counting that as
# answered) - and, new in task W13-A1, EVERY part index at all when `plan_first.
# hedge_sentences(composed)` is non-empty: a composed answer can hedge ("My lookup covered
# only <one level>, so I can't say whether ...") without ever using a word
# `answer_check.refusal_sentences` recognises, so CHECK read the comparison as addressed and
# no retry happened on the recorded run. Both the empty-result half and the hedge half are
# pure Python over data already in hand (the first pass's own `results`, the already-composed
# `composed` text), so BOTH are computed BEFORE CHECK is even attempted and do not depend on
# CHECK succeeding, parsing, or being reachable at all - a CHECK failure only means its OWN
# third of the union contributes nothing, never that the other two are skipped too. An empty
# union (CHECK found nothing, no part came back empty, and the composed answer does not
# hedge) ships the composed answer exactly as `[]` alone used to.
#
# FAILS SAFE, but to TWO DIFFERENT targets depending on whether a composed answer already
# exists (ruling W11-R1, which revised the original requirement-4 text below).
#
# Before the FIRST compose has produced anything (PLAN failing, the initial EXECUTE raising,
# or that first compose call itself raising), there is nothing yet to keep - this is
# requirement 4's original "fall back to the NORMAL PATH's answer for the whole question":
# `_run_plan_first` yields exactly one `("plan_first_fallback", "")` and stops;
# `stream_response` responds to that by simply NOT returning - letting the pre-existing
# tool-choice turn and dispatch run for the original question exactly as if PLAN_FIRST had
# decided "one part" from the start.
#
# ONCE the first compose HAS produced an answer, CHECK is a REFINEMENT, not a gate (ruling
# W11-R1) - and task W12-A1 keeps that guarantee while widening what can trigger a retry: the
# check call itself raising, its reply failing to parse, the retry set's own re-run raising, or
# the SECOND compose raising all KEEP that first composed answer instead - `_run_plan_first`
# yields `("plan_first_answer", composed)`, the SAME success event, not the fallback one. The
# normal path is never reached once a composed answer exists.
#
# Either way, any tool_start/tool_done events already emitted before a failure stay in the
# stream (SSE is append-only) - accepted as-is, not worked around: a human reading a trace
# live may see two separate tool-call sequences for one turn on a PLAN/EXECUTE/first-compose
# fallback (the plan-first attempt's own, then the normal path's), which is harmless but
# worth knowing.
# =============================================================================================

def _write_question_plan(client, model, answer_temp: float, question_text: str,
                          use_claude: bool):
    """The ONE plan call (task brief requirement 1), on the answer role's own provider: reads
    the user's question and returns its parts, parsed defensively
    (`plan_first.parse_planner_response`) - `None` for a single-part question, malformed JSON,
    or anything else that does not resolve to at least 2 usable parts, which the caller treats
    as "the normal path, unchanged, no further plan-first calls this turn"."""
    user_text = build_planner_user_text(question_text)
    plan_contents = [types.Content(role="user", parts=[types.Part(text=user_text)])]
    if use_claude:
        from app.services.llm_provider import generate_answer_text
        raw = generate_answer_text(system_text=PLANNER_SYSTEM_PROMPT,
                                    contents=plan_contents, name="plan_first_plan")
    else:
        response = client.models.generate_content(
            model=model, contents=plan_contents,
            config=apply_llm_seed(types.GenerateContentConfig(
                system_instruction=PLANNER_SYSTEM_PROMPT, temperature=answer_temp)),
        )
        raw = _checked_answer_text(response)
    return parse_planner_response(raw)


def _write_check_response(client, model, answer_temp: float, parts, composed_answer: str,
                           use_claude: bool):
    """The ONE check call (task brief requirement 4), on the answer role's own provider: reads
    the parts and the answer composed for them, and returns which parts (already converted
    down to 0-based indexes) it did not address - `[]` for a clean check (ship the composed
    answer as-is), or `None` when the reply does not parse into the expected shape at all,
    which the caller (ruling W11-R1: CHECK is a refinement, not a gate) treats the SAME as
    `[]` would have been treated BEFORE this ruling existed - keep and ship the already-
    composed answer, never fall back to the normal path for a CHECK-stage problem."""
    user_text = build_check_user_text(parts, composed_answer)
    check_contents = [types.Content(role="user", parts=[types.Part(text=user_text)])]
    if use_claude:
        from app.services.llm_provider import generate_answer_text
        raw = generate_answer_text(system_text=CHECK_SYSTEM_PROMPT,
                                    contents=check_contents, name="plan_first_check")
    else:
        response = client.models.generate_content(
            model=model, contents=check_contents,
            config=apply_llm_seed(types.GenerateContentConfig(
                system_instruction=CHECK_SYSTEM_PROMPT, temperature=answer_temp)),
        )
        raw = _checked_answer_text(response)
    return parse_check_response(raw, len(parts))


def _run_plan_parts(indexed_parts, base_text: str, *, broaden: bool, user_id, supabase_client,
                     has_documents: bool, text_to_sql_enabled: bool, structured_tables):
    """Runs the app's own tools for each part in `indexed_parts` - a list of (ORIGINAL 0-based
    index into the full plan, part dict) pairs, so a RETRY subset's own tool_start/tool_done
    events still name the part's original number, never its position within the retry
    (requirement 2's trace visibility). Against ITS OWN text, or that text broadened by
    `base_text` (the original question) when `broaden` - requirement 4's re-run, "the part
    text broadened by the question's own subject".

    `broaden` ALSO means "run BOTH tools again" literally (requirement 4): a retried part
    tries structured-data AND documents regardless of what it was originally labelled, because
    a wrong label is exactly why it may have gone unanswered the first time. A first (not
    retried) pass still honours each part's own declared source - WITH ONE EXCEPTION
    (requirement 3, task W12-A1): a part whose own text
    `table_router.asks_about_maintenance_frequency` also runs BOTH tools on this first pass,
    whatever it was declared. A "how often" question reads like a manual question just as
    easily as a structured lookup, so the planner can mislabel it either way, and the data
    it needs may equally be sitting in either kind of source - each tool is still gated by its
    own capability below either way, so forcing "both" here never bypasses `has_documents`/
    `text_to_sql_enabled`.

    Yields a tool_start/tool_done pair per tool actually attempted (gated by the capability
    being on for this turn either way) and returns a list of (index, result) pairs, same
    length and order as `indexed_parts` - `result` is `{"sql": str|None, "doc": str|None}`,
    `None` meaning that tool was never attempted for this part (not "attempted and found
    nothing", which is an empty string with its own labelled line - see
    `plan_first.build_compose_system`).

    Raises on a genuine tool failure rather than swallowing it - the caller's own try is what
    makes the whole plan-first flow fail safe; this function does not duplicate that (same
    contract as `_second_look_sql`/`_second_look_search`, which it calls directly)."""
    results = []
    for idx, part in indexed_parts:
        part_text = part.get("question", "")
        run_text = build_broadened_text(part_text, base_text) if broaden else part_text
        source = "both" if broaden else (part.get("source") or "both")
        # Requirement 3 (task W12-A1): a frequency part gets BOTH tools on its FIRST pass
        # whatever it was declared - never on the retry pass, where `broaden` already forces
        # "both" for every retried part regardless of this predicate.
        if not broaden and asks_about_maintenance_frequency(part_text):
            source = "both"

        sql_text = None
        if source in ("data", "both") and text_to_sql_enabled:
            yield ("tool_start", json.dumps({"tool": "query_structured_data",
                                              "args": {"question": run_text}}))
            sql_text = _second_look_sql(run_text, user_id, supabase_client, structured_tables)
            yield ("tool_done", json.dumps({"tool": "query_structured_data",
                                            "detail": f"Plan part {idx + 1} complete"}))

        doc_text = None
        if source in ("documents", "both") and has_documents:
            yield ("tool_start", json.dumps({"tool": "search_documents",
                                              "args": {"query": run_text}}))
            doc_text, doc_count = _second_look_search(run_text, user_id, supabase_client)
            yield ("tool_done", json.dumps({
                "tool": "search_documents",
                "detail": f"Plan part {idx + 1}: found {doc_count} results"}))

        results.append((idx, {"sql": sql_text, "doc": doc_text}))
    return results


def _tools_ran_from_results(results) -> list:
    """Which tool NAMES actually ran across every part's own result (for `_buffered_answer`'s
    `tools_ran`, which `answer_check.find_problems`'s REFUSED_WITHOUT_SEARCH reads) - `None`
    means "never attempted", so this is accurate rather than a hardcoded guess at what
    plan-first always tries."""
    tools = []
    if any(r["sql"] is not None for r in results):
        tools.append("query_structured_data")
    if any(r["doc"] is not None for r in results):
        tools.append("search_documents")
    return tools


def _empty_first_pass_indexes(results) -> set:
    """Which 0-based part indexes ran their structured-data tool on the FIRST pass and got
    back nothing (task W12-A1, requirement 4): the recorded defect is a part whose SQL came
    back empty ("Query returned no results", including the deliberate no-match sentinel a
    SQL writer can return) being silently accepted as "answered" because the part's own
    refusal never made it into the composed answer for CHECK to notice.

    `result["sql"]` is `None` when the structured-data tool was never even ATTEMPTED for
    that part (a documents-only part, or the capability being off for this turn) - only a
    part whose SQL DID run counts here; `sql_loop.result_is_empty` is the SAME empty-result
    test the rest of the app already uses (`openai_client._sql_result_is_empty`'s pinned
    duplicate), so this reads EMPTY exactly the way every other part of the app does.

    Pure and deterministic - no model call, so this half of the retry set never depends on
    CHECK succeeding, parsing, or being called at all (see `_run_plan_first`)."""
    from app.services.sql_loop import result_is_empty
    return {i for i, r in enumerate(results)
            if r["sql"] is not None and result_is_empty(r["sql"])}


def _run_plan_first(client, model, contents, system_base_text: str, answer_temp: float,
                     question_text: str, parts, use_claude: bool, search_fn, *, user_id,
                     supabase_client, has_documents: bool, text_to_sql_enabled: bool,
                     structured_tables):
    """Plan-first, end to end (task W11-A1, ruling W11-R1; retry set widened by task W12-A1):
    EXECUTE every part's own tools, COMPOSE one answer, CHECK it once, and - for the RETRY
    SET (requirement 4, task W12-A1) - re-EXECUTE with the part text broadened and BOTH tools
    tried, then COMPOSE once more. Yields a tool_start/tool_done pair per tool per part, and
    ends with exactly ONE terminal event: `("plan_first_answer", text)` on success, or
    `("plan_first_fallback", "")` on an error in PLAN/EXECUTE/the FIRST compose - the only
    failures with no composed answer yet to keep.

    THE RETRY SET (task W12-A1; widened by task W13-A1 requirement 2) is the UNION of THREE
    sources, computed once, after the FIRST compose: CHECK's own named parts
    (`_write_check_response`'s `unanswered`, when the call succeeds AND parses),
    `_empty_first_pass_indexes(results)` - every part whose structured-data tool ran on the
    first pass and came back empty - and, new in task W13-A1, EVERY part index when
    `plan_first.hedge_sentences(composed)` finds the composed answer hedging (a sentence
    `answer_check.refusal_sentences` catches, or one matching `plan_first`'s own narrower
    hedge vocabulary). The second and third sources need no model call at all, which is
    exactly why neither depends on CHECK: a CHECK that raises or returns unparseable JSON
    contributes an EMPTY set to the union rather than aborting anything, so an empty-result
    part or a hedging answer still gets retried even when CHECK itself failed. The union is
    de-duplicated by construction (all three are sets of the same 0-based indexes), so a
    part named by more than one source is still retried exactly once.

    RULING W11-R1: CHECK is a refinement, not a gate - and task W12-A1 keeps that guarantee
    while widening what triggers a retry. Once the FIRST compose has produced an answer, the
    check call itself raising, its reply failing to parse, a named/empty part's re-run
    raising, or the SECOND compose raising all KEEP and yield that first composed answer
    (`("plan_first_answer", composed)`) rather than discarding it for the normal-path
    fallback - only PLAN, the initial EXECUTE, and the FIRST compose can still trigger
    `("plan_first_fallback", "")`, because only THOSE have no composed answer to fall back
    on. The caller is responsible for actually running the normal path when it sees the
    fallback event; this function never does so itself - see the module-level comment above
    for the full fail-safe contract."""
    try:
        indexed_results = yield from _run_plan_parts(
            list(enumerate(parts)), question_text, broaden=False, user_id=user_id,
            supabase_client=supabase_client, has_documents=has_documents,
            text_to_sql_enabled=text_to_sql_enabled, structured_tables=structured_tables)
    except Exception as e:
        logger.warning(f"plan-first: a part's tool call failed ({type(e).__name__}: {e}); "
                       f"falling back to the normal path (nothing composed yet to keep)")
        yield ("plan_first_fallback", "")
        return
    results = [r for _, r in indexed_results]

    composed_system = build_compose_system(system_base_text, parts, results)
    try:
        composed = _buffered_answer(client, model, contents, composed_system, answer_temp,
                                     question_text, [r["sql"] for r in results if r["sql"]],
                                     [r["doc"] for r in results if r["doc"]],
                                     _tools_ran_from_results(results), search_fn, use_claude)
    except Exception as e:
        logger.warning(f"plan-first: the compose call failed ({type(e).__name__}: {e}); "
                       f"falling back to the normal path (nothing composed yet to keep)")
        yield ("plan_first_fallback", "")
        return

    # From here on COMPOSE has already produced `composed` - ruling W11-R1 says CHECK is a
    # refinement, not a gate: every failure below KEEPS `composed` rather than discarding it.
    #
    # The empty-result half of the retry set (task W12-A1, requirement 4) is computed from
    # `results` alone - no model call, so it can never fail and never depends on CHECK.
    #
    # RULING W12-R8 (fix round 1): this union is UNCONDITIONAL on a frequency part too - a
    # part requirement 3 forced onto BOTH tools is retried on an empty SQL result even when
    # its OWN document search already fully answered it and CHECK found nothing wrong. Kept
    # deliberately, not a bug: a recorded case found only one of two schedule rows through
    # the document search alone, so a second, broadened try at the data path is worth one
    # extra retry round even on an already-correct answer - the cost is bounded (at most one
    # extra round, same as any other retry) and ruling W11-R1's guarantee still holds (the
    # already-good pass-1 content is never discarded, only ever added to or repeated).
    empty_indexes = _empty_first_pass_indexes(results)

    # Task W13-A1, requirement 2 - HEDGE RETRY. A recorded run's composed answer said two
    # counts "agree" while a later sentence hedged ("My lookup covered only <one level>, so
    # I can't say whether ...") - no word of that sentence is in `answer_check.
    # refusal_sentences`'s own vocabulary, so CHECK read the comparison as addressed and
    # shipped it clean. `plan_first.hedge_sentences` widens the vocabulary that reads
    # `composed` for exactly this shape; a non-empty result means EVERY part is added to the
    # retry set, not just whichever part the hedge happens to be about - the sentence alone
    # cannot say which, and ruling W11-R1's guarantee (the first composed answer is never
    # discarded, only ever added to or repeated) makes retrying every part safe. Pure Python
    # over `composed`'s own text, so - like the empty-result half above - it never depends on
    # CHECK succeeding, parsing, or being reachable at all.
    hedge_indexes = set(range(len(parts))) if hedge_sentences(composed) else set()

    check_unanswered = set()
    try:
        unanswered = _write_check_response(client, model, answer_temp, parts, composed,
                                           use_claude)
        if unanswered:
            check_unanswered = set(unanswered)
        elif unanswered is None:
            logger.warning("plan-first: the check call returned unparseable JSON; relying "
                           "on the empty-result retry alone for this turn (ruling W11-R1 / "
                           "task W12-A1: the empty-part retry does not depend on CHECK)")
    except Exception as e:
        logger.warning(f"plan-first: the check call failed ({type(e).__name__}: {e}); "
                       f"relying on the empty-result retry alone for this turn (ruling "
                       f"W11-R1 / task W12-A1: the empty-part retry does not depend on "
                       f"CHECK)")

    # THE UNION (task W12-A1; widened by task W13-A1): CHECK's own named parts (when it
    # parsed), plus every part whose first-pass SQL came back empty, plus - when the composed
    # answer hedges - every part at all - sorted, de-duplicated by set union. An empty union
    # means none of the three sources found anything to retry: ship the composed answer, same
    # as today.
    retry_set = sorted(check_unanswered | empty_indexes | hedge_indexes)
    if not retry_set:
        yield ("plan_first_answer", composed)
        return

    try:
        retry_results = yield from _run_plan_parts(
            [(i, parts[i]) for i in retry_set], question_text, broaden=True, user_id=user_id,
            supabase_client=supabase_client, has_documents=has_documents,
            text_to_sql_enabled=text_to_sql_enabled, structured_tables=structured_tables)

        merged = list(results)
        for idx, new_result in retry_results:
            merged[idx] = new_result

        composed_system2 = build_compose_system(system_base_text, parts, merged)
        final_answer = _buffered_answer(client, model, contents, composed_system2, answer_temp,
                                        question_text, [r["sql"] for r in merged if r["sql"]],
                                        [r["doc"] for r in merged if r["doc"]],
                                        _tools_ran_from_results(merged), search_fn, use_claude)
    except Exception as e:
        logger.warning(f"plan-first: the retry set's re-run or the second compose failed "
                       f"({type(e).__name__}: {e}); keeping the already-composed answer "
                       f"instead of falling back (ruling W11-R1)")
        yield ("plan_first_answer", composed)
        return
    yield ("plan_first_answer", final_answer or composed)


def _covers_every_building(supabase_client, user_id, buildings) -> bool:
    """True when `buildings` holds every building this user has, so there is nothing to narrow. A list
    that cannot be read counts as False: refusing is safe, answering from the wrong building is not."""
    try:
        rows = supabase_client.table("buildings").select("id").eq("user_id", user_id).execute().data or []
    except Exception as e:  # noqa: BLE001 - any failure means "not known", which is a refusal
        logger.warning("the user's buildings could not be read (%s: %s)", type(e).__name__, e)
        return False
    return bool(rows) and {r["id"] for r in rows} <= set(buildings)


@traceable(name="gemini_chat", run_type="llm")
def stream_response(
    messages: List[dict],
    thread_id: Optional[str] = None,
    user_id: Optional[str] = None,
    supabase_client=None,
    has_documents: bool = False,
    has_structured_data: bool = False,
    structured_tables: Optional[List[dict]] = None,
    manual_metadata_filter: Optional[dict] = None,
    buildings: Optional[List[str]] = None,
) -> Generator[tuple[str, str], None, None]:
    """
    Stream a Gemini chat completion with tool calling for document search.
    Uses Gemini's automatic function calling — the SDK handles the tool loop
    and thought_signature internally.
    """
    # Last TWO user turns: pronoun follow-ups ("where exactly are they
    # installed?") carry their subject in the previous turn — windowing and
    # excerpt trimming need those terms or the relevant passage gets cut.
    _user_turns = [m["content"] for m in messages if m["role"] == "user"][-2:]
    _current_question.set(" ".join(_user_turns))

    # Agent mode (ON by default since v1.5; AGENT_MODE=0 turns it off): one model, an index and
    # four read-only tools answer the whole question instead of the pipeline below - see
    # agent_mode.py. If its model cannot be built from this configuration (no key, no SDK), the
    # pipeline below answers and a warning says why; any other error is not swallowed.
    # The pipeline below does not narrow by building. So whenever it would answer - agent mode off, or
    # on but unable to start - a chat limited to some of the user's buildings gets one ("error", reason)
    # event instead of an answer read from every building.
    from app.services import agent_mode
    why = "agent mode is off (AGENT_MODE)"
    if agent_mode.agent_mode_enabled() and supabase_client and user_id:
        try:
            adapter = agent_mode.adapter_from_env()
        except (ValueError, ImportError) as e:
            why = f"the agent model cannot start: {e}"
            logger.warning("agent mode is on but cannot start (%s) - answering with the classic pipeline. "
                           "Set the agent model's key, or AGENT_MODE=0 to use the classic pipeline on purpose.", e)
        else:
            yield from agent_mode.stream_agent(messages, user_id, supabase_client, adapter=adapter,
                                               buildings=buildings)
            return
    if buildings is not None and not _covers_every_building(supabase_client, user_id, buildings):
        logger.warning("refusing a chat limited to some buildings: %s", why)
        yield ("error", f"building filtering needs agent mode; {why}")
        return

    # Claude path (task W9-A1): LLM_PROVIDER_ANSWER=anthropic sends each of the four
    # answer prompts below to Claude instead - same system text, same conversation
    # turns (merged onto Claude's role pair), the same configured answer temperature
    # as its source of truth (though never actually sent as a request parameter -
    # see llm_provider's module docstring for why). Read once here; unset/"gemini"
    # (default) leaves every branch below byte-identical to before this task.
    # ANSWER_CHECK=1's own buffered re-check path (_generate_checked_answer, below)
    # is Gemini-only machinery gated by a separate flag - not one of the four
    # prompts this switch covers - and is deliberately left untouched regardless of
    # this switch; see the task report.
    from app.services.llm_provider import get_llm_provider, stream_answer_text, generate_tool_choice

    _answer_on_claude = get_llm_provider("answer") == "anthropic"

    # If manual filter is set, pre-retrieve and use context injection (no tool calling)
    if manual_metadata_filter and has_documents and supabase_client and user_id:
        last_user_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        chunks = retrieve_chunks(
            query=last_user_msg, user_id=user_id,
            supabase_client=supabase_client, top_k=10,
            metadata_filter=manual_metadata_filter,
        )
        context = "\n\n---\n\n".join(
            f"[Source: {c['file_name']}]\n{_windowed_excerpt(_current_question.get(), c['content'])}" for c in chunks
        ) if chunks else "No relevant documents found."
        system_text = f"""You are a helpful assistant with access to the user's uploaded documents.
Use the provided document excerpts to answer questions accurately.
If the excerpts do not contain enough information to answer, say so and answer from general knowledge if applicable.
{_today_line()}
{OUTPUT_FORMAT_RULES}
{CHANGE_IMPACT_ANSWER_SHAPE}

Document excerpts:
{context}"""

        contents = []
        for msg in messages:
            role = "user" if msg["role"] == "user" else "model"
            contents.append(types.Content(role=role, parts=[types.Part(text=msg["content"])]))

        if _answer_on_claude:
            for text in stream_answer_text(system_text=system_text, contents=contents,
                                           name="answer_manual_filter"):
                yield ("token", text)
            yield ("done", "")
            return

        client = _get_client()
        model = get_llm_model()
        response = client.models.generate_content_stream(
            model=model, contents=contents,
            config=apply_llm_seed(types.GenerateContentConfig(
                system_instruction=system_text, temperature=get_answer_temperature())),
        )
        for chunk in response:
            if chunk.text:
                yield ("token", chunk.text)
        yield ("done", "")
        return

    contents = []
    for msg in messages:
        role = "user" if msg["role"] == "user" else "model"
        contents.append(types.Content(role=role, parts=[types.Part(text=msg["content"])]))

    client = _get_client()
    model = get_llm_model()

    # Check which tools are enabled
    text_to_sql_enabled = get_text_to_sql_enabled() and has_structured_data
    web_search_enabled = get_web_search_enabled()
    # The table menu of the tool choice lists each table's columns as its router
    # card lists them (ruling W7, `_format_structured_tables`). Read once, here, for
    # both places the menu is printed - and only when a menu will be printed.
    table_cards = (_tool_choice_cards(user_id, supabase_client)
                   if text_to_sql_enabled and structured_tables else None)

    # Build dynamic tool list — analyze_document listed first to reduce positional bias
    function_declarations = []
    if has_documents:
        try:
            function_declarations.append(_build_analyze_tool())
        except Exception as e:
            logger.warning(f"Failed to build analyze tool (non-fatal): {e}")
        try:
            function_declarations.append(_build_search_tool())
        except Exception as e:
            logger.warning(f"Failed to build search tool (non-fatal): {e}")
        try:
            function_declarations.append(_build_list_files_tool())
        except Exception as e:
            logger.warning(f"Failed to build list_files tool (non-fatal): {e}")
        try:
            function_declarations.append(_build_tree_tool())
        except Exception as e:
            logger.warning(f"Failed to build tree tool (non-fatal): {e}")
        try:
            function_declarations.append(_build_glob_tool())
        except Exception as e:
            logger.warning(f"Failed to build glob tool (non-fatal): {e}")
        try:
            function_declarations.append(_build_read_document_tool())
        except Exception as e:
            logger.warning(f"Failed to build read_document tool (non-fatal): {e}")
        try:
            function_declarations.append(_build_grep_tool())
        except Exception as e:
            logger.warning(f"Failed to build grep tool (non-fatal): {e}")
        try:
            function_declarations.append(_build_explore_knowledge_base_tool())
        except Exception as e:
            logger.warning(f"Failed to build explore_knowledge_base tool (non-fatal): {e}")
    if text_to_sql_enabled:
        try:
            function_declarations.append(_build_sql_tool(structured_tables, table_cards))
        except Exception as e:
            logger.warning(f"Failed to build SQL tool (non-fatal): {e}")
    if web_search_enabled:
        try:
            function_declarations.append(_build_web_search_tool())
        except Exception as e:
            logger.warning(f"Failed to build web search tool (non-fatal): {e}")

    tools = None
    tool_config = None
    system_text = _build_system_prompt(has_documents, text_to_sql_enabled, web_search_enabled,
                                       structured_tables, table_cards)
    if function_declarations:
        tools = [types.Tool(function_declarations=function_declarations)]
        tool_config = types.ToolConfig(
            function_calling_config=types.FunctionCallingConfig(mode="AUTO")
        )

    config = apply_llm_seed(types.GenerateContentConfig(
        system_instruction=system_text,
        tools=tools,
        tool_config=tool_config,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        # Deterministic tool routing — default temperature makes the
        # search-vs-SQL choice flaky for lookup questions
        temperature=0,
    ))

    # Emit a thinking event when tools are available so the frontend can show status
    if function_declarations:
        tool_names = [fd.name for fd in function_declarations]
        yield ("tool_thinking", json.dumps({"available_tools": tool_names}))

    # Pre-check: detect summarization intent and force analyze_document
    # Gemini Flash has a strong bias toward search_documents even when analyze_document
    # is clearly the right tool. This deterministic override catches the obvious cases.
    forced_tool = None
    if has_documents and function_declarations:
        import re
        last_user_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "").lower()
        summarize_pattern = re.search(r'\b(summarize|summarise|summary|analyze|analyse|review|explain|overview)\b', last_user_msg)
        # Quantitative questions often carry these words too ("what's the total
        # load for block B? explain in simple terms") — those are DATA questions
        # for the SQL tool, never document summarization. Detect and skip.
        # Plurals count ("review the loads"), and pronoun follow-ups ("explain
        # it in simple terms") carry their subject in earlier turns, so those
        # are scanned for the quantitative context too.
        quant_re = (r'\b(totals?|how many|counts?|sums?|averages?|loads?|demands?|ratings?'
                    r'|kw|kva|watts?|amps?|highest|lowest|capacity|breakdowns?)\b')
        quant_scan = last_user_msg
        if re.search(r'\b(it|that|this|them|those)\b', last_user_msg):
            recent = " ".join(str(m.get("content") or "") for m in messages[-4:])
            quant_scan = f"{last_user_msg}\n{recent.lower()}"
        quantitative_pattern = re.search(quant_re, quant_scan)
        if has_structured_data and quantitative_pattern:
            summarize_pattern = None
        if summarize_pattern:
            # Check if user references a specific document (not a generic question)
            generic_terms = {'document', 'documents', 'file', 'files', 'my'}
            words = set(re.findall(r'\b\w+\b', last_user_msg))
            non_generic = words - generic_terms - {summarize_pattern.group()} - {'the', 'a', 'an', 'for', 'me', 'can', 'you', 'please', 'of', 'this', 'that', 'it', 'to', 'in', 'do'}
            if non_generic:
                forced_tool = "analyze_document"
                logger.info(f"Forcing analyze_document — detected summarization intent with specific terms: {non_generic}")

    # Use non-streaming generate_content to handle the full tool call loop
    # Then stream the final response to the user
    from app.services.llm_usage import generate_with_usage

    # PLAN-FIRST (task W11-A1): wired HERE, before the tool-choice turn - the earliest point
    # the brief asks for, and reached with no restructuring: the question and the user's own
    # tables/capabilities (`structured_tables`, `text_to_sql_enabled`, `has_documents`) are
    # already known by here from this function's own parameters and the cheap settings reads
    # just above. NOT reachable from the `manual_metadata_filter` early-return branch at the
    # top of this function (that branch returns long before this point - a separate,
    # pre-existing, rare feature, left unwired for the same reason ANSWER_CHECK/the second
    # look above never touch it either). See the big comment above `_run_plan_first` for the
    # full design. A single-part plan, a malformed/erroring plan call, or ANY error inside
    # EXECUTE/COMPOSE/CHECK all fall through to the code below completely UNCHANGED, exactly
    # as if PLAN_FIRST had never run for this question - requirement 1's "the normal path,
    # unchanged" and requirement 4's "fall back to the normal path's answer for the whole
    # question" are the SAME fall-through, not two different code paths.
    if get_plan_first_enabled():
        _plan_question_text = next((m["content"] for m in reversed(messages)
                                    if m["role"] == "user"), "")
        _plan_answer_temp = get_answer_temperature()
        try:
            _plan_parts = _write_question_plan(client, model, _plan_answer_temp,
                                               _plan_question_text, _answer_on_claude)
        except Exception as e:
            logger.warning(f"plan-first: the plan call failed ({type(e).__name__}: {e}); "
                           f"falling back to the normal path")
            _plan_parts = None

        if _plan_parts:
            _plan_system_base = (
                "You are a helpful assistant. Use the provided tool results to answer the "
                f"user's question accurately.\n{_today_line()}\n{OUTPUT_FORMAT_RULES}\n"
                f"{CHANGE_IMPACT_ANSWER_SHAPE}"
            )

            def _plan_first_search(q):
                found = _execute_search_documents(
                    search_query=q, metadata_filter=None,
                    user_id=user_id, supabase_client=supabase_client,
                )
                if not found:
                    return ""
                windowed = [_windowed_excerpt(_current_question.get(), c["content"])
                           for c in found]
                return "\n\n---\n\n".join(f"[Source: {c['file_name']}]\n{w}"
                                         for c, w in zip(found, windowed))

            for _pf_evt, _pf_data in _run_plan_first(
                client, model, contents, _plan_system_base, _plan_answer_temp,
                _plan_question_text, _plan_parts, _answer_on_claude,
                _plan_first_search if has_documents else None,
                user_id=user_id, supabase_client=supabase_client, has_documents=has_documents,
                text_to_sql_enabled=text_to_sql_enabled, structured_tables=structured_tables,
            ):
                if _pf_evt == "plan_first_answer":
                    if _pf_data:
                        yield ("token", _pf_data)
                    yield ("done", "")
                    return
                elif _pf_evt == "plan_first_fallback":
                    break
                else:
                    yield (_pf_evt, _pf_data)
            # Falling through here (via break, or - defensively - the generator ending
            # without a terminal event) continues into the pre-existing tool-choice turn
            # below, unchanged: plan-first either fully answers the turn (returned above) or
            # changes nothing at all about what happens next.

    # Claude path (task W9-A2): LLM_PROVIDER_TOOLS=anthropic sends this tool-choice turn to
    # Claude instead of Gemini - the SAME system text (`system_text`, above), the SAME merged
    # conversation turns, the SAME function declarations (converted faithfully to Claude's
    # tool shape; see llm_provider.function_declarations_to_claude_tools), tool choice "auto"
    # (Gemini's own mode="AUTO" just above). `generate_tool_choice` returns an object that
    # duck-types the exact attributes every line below this one reads off a non-streaming
    # google-genai response, so NOTHING after this call needed to change for either provider -
    # including the MALFORMED_FUNCTION_CALL check right below (Claude has no equivalent; its
    # finish_reason is always None here, so that check's `and` short-circuits and the branch is
    # simply never taken) and the "no function call" branch further down (the model's own
    # text, read the same way). Temperature is never sent to Claude on this call either (see
    # llm_provider's module docstring); a Claude API error propagates out of this call exactly
    # as a Gemini API error already does - neither is caught here.
    if get_llm_provider("tools") == "anthropic":
        response = generate_tool_choice(
            system_text=system_text,
            contents=contents,
            function_declarations=function_declarations,
            name="chat_tool_loop",
        )
    else:
        response = generate_with_usage(
            client,
            model=model,
            contents=contents,
            config=config,
            name="chat_tool_loop",
        )

    # Handle malformed function calls — retry without tools using context injection
    if (response.candidates and
        response.candidates[0].finish_reason and
        response.candidates[0].finish_reason.name == "MALFORMED_FUNCTION_CALL"):
        logger.warning("Gemini returned MALFORMED_FUNCTION_CALL — falling back to pre-retrieval")
        last_user_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        chunks = _execute_search_documents(
            search_query=last_user_msg, metadata_filter=None,
            user_id=user_id, supabase_client=supabase_client,
        )
        context = "\n\n---\n\n".join(
            f"[Source: {c['file_name']}]\n{_windowed_excerpt(_current_question.get(), c['content'])}" for c in chunks
        ) if chunks else "No relevant documents found."
        fallback_system = f"""You are a helpful assistant with access to the user's uploaded documents.
Use the provided document excerpts to answer questions accurately.
If the excerpts do not contain enough information to answer, say so and answer from general knowledge if applicable.
{_today_line()}
{OUTPUT_FORMAT_RULES}
{CHANGE_IMPACT_ANSWER_SHAPE}

Document excerpts:
{context}"""
        if _answer_on_claude:
            for text in stream_answer_text(system_text=fallback_system, contents=contents,
                                           name="answer_malformed_fallback"):
                yield ("token", text)
            yield ("done", "")
            return

        response_fb = client.models.generate_content_stream(
            model=model, contents=contents,
            config=apply_llm_seed(types.GenerateContentConfig(
                system_instruction=fallback_system, temperature=get_answer_temperature())),
        )
        for chunk in response_fb:
            if chunk.text:
                yield ("token", chunk.text)
        yield ("done", "")
        return

    # Check if we got a function call
    has_function_call = False
    if response.candidates and response.candidates[0].content and response.candidates[0].content.parts:
        for part in response.candidates[0].content.parts:
            if part.function_call:
                has_function_call = True
                break

    if has_function_call:
        # ANSWER_CHECK (task W8-A1): which tools this turn actually invoked, so the checker's
        # REFUSED_WITHOUT_SEARCH can tell "SQL alone" from "SQL, then a cross-check search" -
        # `tool_name` below gets reassigned on a fallback, which loses exactly that distinction
        # for the APPENDED cross-check case (T7's `source_tool` stays TOOL_SQL on purpose).
        tools_used = []
        # ANSWER_CHECK: the exact windowed excerpt text(s) shown to the answer model this
        # turn, across every branch that can produce one - UNGROUNDED_NUMBER's pool.
        excerpt_pool = []
        # Extract the function call
        fc = None
        for part in response.candidates[0].content.parts:
            if part.function_call:
                fc = part.function_call
                break

        args = dict(fc.args) if fc.args else {}
        tool_name = fc.name

        # Override tool choice if forced_tool is set and Gemini picked wrong.
        # (Quantitative questions never reach here — the detection above skips
        # them — so this only redirects genuine summarization requests.)
        if forced_tool and tool_name != forced_tool:
            logger.info(f"Overriding {tool_name} -> {forced_tool} (summarization intent detected)")
            last_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            # Keep the original search query as document_name hint — the ilike
            # fuzzy match in the analyze_document handler will resolve it
            tool_name = forced_tool
            original_query = args.get("query", "") or args.get("question", "") or last_msg
            args = {"document_name": original_query, "question": last_msg}

        logger.info(f"Tool call: {tool_name}(args={args})")

        # Emit tool_start event so frontend can show activity indicator
        yield ("tool_start", json.dumps({"tool": tool_name, "args": args}))

        # Dispatch to the correct tool executor
        if tool_name == "search_documents":
            tools_used.append("search_documents")
            search_query = args.pop("query", "")
            # SEARCH-01: extract optional narrowing args BEFORE metadata_filter
            # assembly so they don't leak into the metadata_filter dict (which
            # would be sent to the RPC as JSON garbage).
            folder_path_arg = args.pop("folder_path", None)
            if folder_path_arg:
                try:
                    from app.services.folder_service import normalize_path as _np
                    # Pitfall 4 chokepoint: the LLM is an untrusted source for
                    # paths; canonicalize before forwarding to the RPC.
                    folder_path_arg = _np(folder_path_arg)
                except ValueError:
                    # Non-canonical path (e.g., '..' segment) — fall back to no
                    # narrowing rather than fail the whole search; the LLM may
                    # have hallucinated the path shape.
                    folder_path_arg = None
            scope_arg = args.pop("scope", None)
            if scope_arg not in ("user", "global", "both", None):
                scope_arg = None
            # 'both' is semantically equivalent to no narrowing on scope; the
            # RPC interprets None as "no narrowing" (d.scope = 'both' is never
            # true since the documents.scope CHECK only allows 'user'|'global').
            rpc_scope = None if scope_arg in ("both", None) else scope_arg
            metadata_filter = {k: v for k, v in args.items() if v is not None} or None
            chunks = _execute_search_documents(
                search_query=search_query,
                metadata_filter=metadata_filter,
                user_id=user_id,
                supabase_client=supabase_client,
                folder_path=folder_path_arg,
                scope=rpc_scope,
            )
            # The model's metadata filters use @> containment against document
            # metadata — when it invents keywords/entities that no document
            # carries, the filter silently zeroes the search. Filters narrow;
            # an EMPTY filtered result means the filter was wrong, not the
            # corpus — retry unfiltered.
            if not chunks and metadata_filter:
                logger.info(f"Filtered search empty (filter={metadata_filter}), retrying unfiltered")
                chunks = _execute_search_documents(
                    search_query=search_query,
                    metadata_filter=None,
                    user_id=user_id,
                    supabase_client=supabase_client,
                    folder_path=folder_path_arg,
                    scope=rpc_scope,
                )
            # The router's paraphrase can drop the very terms that rank the
            # right chunk (same failure mode the SQL path guards against) —
            # also search the user's own wording and merge, paraphrase hits
            # first, capped to the same overall budget. Deliberately unfiltered:
            # this pass is the safety net, it must not inherit a poisoned filter.
            last_user_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            # Run the safety-net pass when the wording differs OR a metadata
            # filter was applied — a verbatim query with a nonzero-but-wrong
            # filtered result otherwise gets no unfiltered look at the corpus.
            if last_user_msg and (metadata_filter or
                                  last_user_msg.strip().lower() != search_query.strip().lower()):
                extra = _execute_search_documents(
                    search_query=last_user_msg,
                    metadata_filter=None,
                    user_id=user_id,
                    supabase_client=supabase_client,
                    folder_path=folder_path_arg,
                    scope=rpc_scope,
                )
                # Interleave the two rankings (paraphrase first) so the top
                # hits of EACH query survive the cap — appending would let the
                # paraphrase's tail crowd out the user-wording's best hits.
                merged, seen = [], set()
                for pair in zip_longest(chunks, extra):
                    for c in pair:
                        if c is not None and (c["document_id"], c["content"]) not in seen:
                            seen.add((c["document_id"], c["content"]))
                            merged.append(c)
                chunks = merged[:14]
            if chunks:
                from collections import Counter
                doc_counts = Counter(c["file_name"] for c in chunks)
                windowed = [_windowed_excerpt(_current_question.get(), c["content"]) for c in chunks]
                excerpt_pool.extend(windowed)  # ANSWER_CHECK: UNGROUNDED_NUMBER's pool
                result_text = "\n\n---\n\n".join(
                    f"[Source: {c['file_name']}]\n{w}" for c, w in zip(chunks, windowed)
                )
                dominant_doc, dominant_count = doc_counts.most_common(1)[0]
                if dominant_count / len(chunks) >= 0.6:
                    result_text += (
                        f"\n\nNote: {dominant_count}/{len(chunks)} results came from '{dominant_doc}'. "
                        f"If these excerpts are insufficient, suggest the user ask to analyze that document in full."
                    )
                yield ("tool_done", json.dumps({"tool": tool_name, "detail": f"Found {len(chunks)} relevant excerpts"}))
            elif web_search_enabled:
                # Fallback: document search returned nothing, try web search
                logger.info(f"search_documents returned empty, falling back to web_search for: {search_query}")
                yield ("tool_done", json.dumps({"tool": tool_name, "detail": "No documents found"}))
                yield ("tool_start", json.dumps({"tool": "web_search", "args": {"query": search_query}}))
                from app.services.web_search import execute_web_search
                result_text = execute_web_search(search_query)
                tool_name = "web_search"
                yield ("tool_done", json.dumps({"tool": "web_search", "detail": "Web results retrieved"}))
            else:
                result_text = "No relevant documents found."
                yield ("tool_done", json.dumps({"tool": tool_name, "detail": "No documents found"}))

        elif tool_name == "query_structured_data":
            tools_used.append("query_structured_data")
            from app.services.sql_tool import (column_value_reader, execute_sql_query,
                                               place_code_resolver, route_tables)
            from app.services.sql_loop import (APPENDED_CROSSCHECKS, COUNT_CROSSCHECK,
                                               CROSSCHECK_EXCERPTS, EMPTY,
                                               iter_sql_investigation)
            question = args.get("question", "")
            # The router's paraphrase can drop parts of the user's intent
            # (e.g. "total load" reduced to "which panels") — always give the
            # SQL generator the original wording too
            last_user_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            if last_user_msg and last_user_msg.strip().lower() not in question.strip().lower():
                question = f"{last_user_msg}\n(Additional context from the assistant: {question})"

            # THE BOUNDED INVESTIGATION (spec 2026-09-23 §3). This used to be one
            # `execute_sql_query` plus two inline document fallbacks. `sql_loop`
            # now owns all three: it runs the query, INSPECTS the result text by
            # code, re-queries on a deficiency it can name (a list with no
            # identifier column, a two-column answer to a specs question, no rows
            # at all), cross-checks a quantity against the documents, and performs
            # the same two terminal fallbacks — word for word, so
            # `SQL_LOOP_MAX_STEPS=1` is today's behaviour, today's event sequence
            # included (pinned literally by `tests/test_sql_loop_wiring.py` §5).
            #
            # THE EVENT MAPPING, and why the first step is special. The dispatcher
            # above already yielded a `tool_start` for this tool call, and that
            # event IS step 1's — so step 1 announces nothing of its own and a
            # second step is the first to do so, carrying its number and the issue
            # that caused it. A step's `tool_done` is held back until the next
            # event says what it is: a terminal fallback REPLACES it with today's
            # wording, because today that fallback's `tool_done` was the only one
            # the step ever got. Emitting both would put a new event on the
            # trajectory the ruler scores.
            found_count = [0]
            step_counter = [0]

            def _execute_sql_for_loop(sql_question, sql_user_id, sql_sb) -> str:
                """`execute_sql_query`, with an exception on a RE-query turned into the
                failure text the loop already knows how to route (Task 4 review, I-1).

                `execute_sql_query` catches its own DuckDB errors, but its `try` opens
                BELOW the SQL-generation call and BELOW the `structured_data` fetch — so a
                Gemini 429/503 or a PostgREST error raises out of it. Today that could
                happen once per question and the outer dispatch turned it into an SSE
                error. With the loop it can happen on step 2 of a question whose step 1
                already decided to look again — and today that same question reached the
                document fallback and was ANSWERED. Losing that answer is a regression the
                loop would have introduced, and on the paid AFTER run it would read as a
                quality change rather than as a new failure mode.

                Step 1 is deliberately left unguarded: the outer dispatch has always
                handled it, and guarding it would move the `max_steps=1` behaviour that
                §5 of the wiring test pins."""
                step_counter[0] += 1
                if step_counter[0] == 1:
                    return execute_sql_query(sql_question, sql_user_id, sql_sb)
                try:
                    return execute_sql_query(sql_question, sql_user_id, sql_sb)
                except Exception as e:
                    logger.warning(f"sql_loop: step {step_counter[0]} raised "
                                   f"({type(e).__name__}: {e}); treating it as a failed "
                                   f"query so the documents still get a chance")
                    return f"SQL query failed: {e}"

            def _search_documents_for_loop(query: str) -> str:
                """The loop's `search`: today's excerpt block, plus the chunk count
                the closing `tool_done` reports (the loop is handed text, so the
                count has to be recorded here or it is lost)."""
                tools_used.append("search_documents")
                chunks = _execute_search_documents(
                    search_query=query,
                    metadata_filter=None,
                    user_id=user_id,
                    supabase_client=supabase_client,
                )
                found_count[0] = len(chunks) if chunks else 0
                if not chunks:
                    return ""
                windowed = [_windowed_excerpt(_current_question.get(), c["content"]) for c in chunks]
                # ANSWER_CHECK (task W8-A1): the exact excerpt text the loop showed the
                # answer model, for UNGROUNDED_NUMBER's grounding pool - never the raw
                # chunk, which may run on well past what the model was actually shown.
                excerpt_pool.extend(windowed)
                return "\n\n---\n\n".join(
                    f"[Source: {c['file_name']}]\n{w}" for c, w in zip(chunks, windowed)
                )

            try:
                # I-3: the cards the inspector reasons about must be cards the SQL
                # writer could actually have used. `execute_sql_query` narrows to the
                # LIVE tables and falls back to the full schema when the selection
                # matches none, so a card for a table that is not live was never on
                # offer; demanding a column of it would spend a step for nothing.
                routed_cards = route_tables(
                    question, user_id, supabase_client,
                    live_table_names=[t.get("table_name")
                                      for t in (structured_tables or [])
                                      if isinstance(t, dict) and t.get("table_name")])
            except Exception as e:
                logger.warning(f"sql_loop: could not route the cards "
                               f"({type(e).__name__}: {e}); the investigation "
                               f"runs without them")
                routed_cards = []

            pending_done = None
            searched_kind = None
            for _evt, _payload in iter_sql_investigation(
                question, user_id, supabase_client,
                execute=_execute_sql_for_loop,
                # No documents means no fallback and no cross-check, exactly as
                # today's two `and has_documents` guards did.
                search=_search_documents_for_loop if has_documents else None,
                routed_cards=routed_cards,
                max_steps=get_sql_loop_max_steps(),
                # The document index is searched with the USER's own wording; the
                # augmented `question` above carries the router's paraphrase,
                # which dilutes keyword ranking.
                user_question=last_user_msg or question,
                # spec-fix7(c): an EMPTY re-query lists the real values of the
                # columns the failed WHERE filtered, read from this user's tables
                # exactly as the executor loads them. Lazy - building the reader
                # reads nothing, and the loop asks it only when a re-query that
                # carries the values can still be sent - so SQL_LOOP_MAX_STEPS=1
                # never reads at all.
                column_values=column_value_reader(user_id, supabase_client),
                # Task W13-A1: the question's own printed place codes, resolved to location
                # ids the same way the SQL-generation prompt resolves them. Lazy, same as
                # column_values above - costs nothing unless PLACE_NOT_FILTERED asks for it.
                place_codes=place_code_resolver(user_id, supabase_client),
            ):
                if _evt == "step":
                    if pending_done:
                        yield pending_done
                        pending_done = None
                    if _payload["step"] > 1:
                        yield ("tool_start", json.dumps({
                            "tool": "query_structured_data",
                            "args": {"question": question,
                                     "step": _payload["step"],
                                     "issue": _payload["issue"]},
                        }))
                elif _evt == "step_done":
                    issues_found = _payload["issues_found"]
                    rows = _payload["rows"]
                    # "1 rows" is the kind of detail that makes a careful reader
                    # distrust the numbers printed next to it (M-2).
                    counted = f"step {_payload['step']}: {rows} row{'' if rows == 1 else 's'}"
                    if issues_found:
                        detail = f"{counted} — {issues_found[0]}"
                    elif _payload["step"] == 1:
                        # Today's wording for the one-step case, unchanged.
                        detail = "Query executed"
                    else:
                        detail = counted
                    pending_done = ("tool_done", json.dumps({
                        "tool": "query_structured_data", "detail": detail}))
                elif _evt == "crosscheck":
                    searched_kind = _payload["kind"]
                    if searched_kind in APPENDED_CROSSCHECKS:
                        if pending_done:
                            yield pending_done
                            pending_done = None
                        # T7: the same APPENDED treatment for a contact/warranty question
                        # as for a quantity one — this must never fall into the `else`
                        # branch below, which reports "SQL failed, falling back".
                        logger.info(
                            f"{'quantity' if searched_kind == COUNT_CROSSCHECK else 'contact/warranty'} "
                            f"question — cross-checking the documents for: {_payload['query']}")
                        yield ("tool_start", json.dumps({
                            "tool": "search_documents",
                            "args": {"query": _payload["query"], "purpose": "cross-check"},
                        }))
                    else:
                        pending_done = None
                        logger.info(
                            f"SQL {'returned no data' if searched_kind == EMPTY else 'failed'}, "
                            f"falling back to search_documents for: {_payload['query']}")
                        yield ("tool_done", json.dumps({
                            "tool": "query_structured_data",
                            "detail": ("No rows — checking documents"
                                       if searched_kind == EMPTY
                                       else "SQL failed, falling back"),
                        }))
                        yield ("tool_start", json.dumps({
                            "tool": "search_documents",
                            "args": {"query": _payload["query"]},
                        }))
                elif _evt == "final":
                    if pending_done:
                        yield pending_done
                        pending_done = None
                    result_text = _payload.result_text
                    # Today's reassignment, now reported by the loop rather than
                    # re-derived here: "search_documents" once a fallback has
                    # supplied the text, "query_structured_data" otherwise.
                    tool_name = _payload.source_tool
                    if searched_kind is not None:
                        # An appended cross-check (quantity or, T7, contact/warranty —
                        # `APPENDED_CROSSCHECKS`) retrieves up to 12 chunks and APPENDS at
                        # most CROSSCHECK_EXCERPTS of them; reporting 12 would tell the user
                        # (and the trace) that twelve records were weighed against the
                        # table's figure when three were (M-1). A terminal fallback
                        # appends everything it retrieved, so it reports everything.
                        reached = (min(found_count[0], CROSSCHECK_EXCERPTS)
                                   if searched_kind in APPENDED_CROSSCHECKS else found_count[0])
                        yield ("tool_done", json.dumps({
                            "tool": ("search_documents"
                                     if searched_kind in APPENDED_CROSSCHECKS else tool_name),
                            "detail": f"Found {reached} results",
                        }))

        elif tool_name == "web_search":
            from app.services.web_search import execute_web_search
            query = args.get("query", "")
            result_text = execute_web_search(query)
            yield ("tool_done", json.dumps({"tool": "web_search", "detail": "Web results retrieved"}))

        elif tool_name == "analyze_document":
            from app.services.sub_agent import run_sub_agent
            doc_name = args.get("document_name", "")
            question = args.get("question", "")

            # Resolve document_name → document_id via fuzzy match
            doc = _resolve_document(supabase_client, user_id, doc_name)

            if not doc.data:
                if has_structured_data:
                    # No document by that name, but the user has tabular data —
                    # the "document name" is usually a misrouted data question
                    # (e.g. "explain the total load for block B"), so answer it
                    # with SQL instead of dead-ending.
                    logger.info(f"analyze_document found no match for '{doc_name}', falling back to SQL")
                    yield ("tool_done", json.dumps({"tool": tool_name, "detail": "No matching document, trying tables"}))
                    tool_name = "query_structured_data"
                    yield ("tool_start", json.dumps({"tool": tool_name, "args": {"question": question}}))
                    from app.services.sql_tool import execute_sql_query
                    result_text = execute_sql_query(question or doc_name, user_id, supabase_client)
                    # A doc-flavored question ("how often do the water
                    # filters need changing?") lands here too when its topic
                    # phrase fuzzy-matches no file name — and the tables may
                    # return rows that are RELATED but can't answer it (circuit
                    # locations vs a maintenance schedule). Always add document
                    # excerpts; the answer model picks the source that answers.
                    logger.info("analyze->no doc-name match: combining SQL result with document search")
                    yield ("tool_done", json.dumps({"tool": tool_name, "detail": "Also checking documents"}))
                    tool_name = "search_documents"
                    yield ("tool_start", json.dumps({"tool": tool_name, "args": {"query": question or doc_name}}))
                    chunks = _execute_search_documents(
                        search_query=question or doc_name,
                        metadata_filter=None,
                        user_id=user_id,
                        supabase_client=supabase_client,
                    )
                    if chunks:
                        doc_context = "\n\n---\n\n".join(
                            f"[Source: {c['file_name']}]\n{_windowed_excerpt(_current_question.get(), c['content'])}" for c in chunks
                        )
                        sql_part = "" if _sql_result_is_empty(result_text) else (
                            "Tabular data result:\n" + result_text + "\n\n---\n\n"
                        )
                        result_text = sql_part + "Document excerpts:\n\n" + doc_context
                else:
                    result_text = f"No document matching '{doc_name}' found."
            else:
                doc_id = doc.data[0]["id"]
                actual_name = doc.data[0]["file_name"]
                sub_agent_result = ""
                for evt_type, evt_data in run_sub_agent(doc_id, actual_name, question, user_id, supabase_client):
                    yield (evt_type, evt_data)
                    if evt_type == "sub_agent_done":
                        sub_agent_result = evt_data
                result_text = sub_agent_result

        elif tool_name == "list_files":
            from app.services.exploration_tools.list_files import list_files as _list_files
            from app.services.exploration_tools.schemas import ListFilesArgs
            try:
                parsed_args = ListFilesArgs(**args)
            except Exception as e:
                result_text = json.dumps({
                    "tool": "list_files",
                    "error": "INVALID_ARGS",
                    "message": str(e),
                })
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": "Invalid arguments",
                }))
            else:
                tool_result = _list_files(parsed_args, user_id, supabase_client)
                result_text = json.dumps(tool_result)
                total = tool_result.get("total", 0) if isinstance(tool_result, dict) else 0
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": f"{total} entries at {parsed_args.path}",
                }))

        elif tool_name == "tree":
            from app.services.exploration_tools.tree import tree as _tree
            from app.services.exploration_tools.schemas import TreeArgs
            try:
                parsed_args = TreeArgs(**args)
            except Exception as e:
                result_text = json.dumps({
                    "tool": "tree",
                    "error": "INVALID_ARGS",
                    "message": str(e),
                })
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": "Invalid arguments",
                }))
            else:
                tool_result = _tree(parsed_args, user_id, supabase_client)
                result_text = json.dumps(tool_result)
                if isinstance(tool_result, dict):
                    tf = tool_result.get("total_folders", 0)
                    td = tool_result.get("total_docs", 0)
                    detail = f"{tf} folders, {td} docs"
                else:
                    detail = "tree complete"
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": detail,
                }))

        elif tool_name == "glob":
            from app.services.exploration_tools.glob_match import glob_match as _glob
            from app.services.exploration_tools.schemas import GlobArgs
            try:
                parsed_args = GlobArgs(**args)
            except Exception as e:
                result_text = json.dumps({
                    "tool": "glob",
                    "error": "INVALID_ARGS",
                    "message": str(e),
                })
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": "Invalid arguments",
                }))
            else:
                tool_result = _glob(parsed_args, user_id, supabase_client)
                result_text = json.dumps(tool_result)
                if isinstance(tool_result, dict):
                    tm = tool_result.get("total_matches", 0)
                    detail = f"{tm} matches for {parsed_args.pattern!r}"
                else:
                    detail = "glob complete"
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": detail,
                }))

        elif tool_name == "read_document":
            from app.services.exploration_tools.read_document import read_document as _read_document
            from app.services.exploration_tools.schemas import ReadDocumentArgs
            try:
                parsed_args = ReadDocumentArgs(**args)
            except Exception as e:
                result_text = json.dumps({
                    "tool": "read_document",
                    "error": "INVALID_ARGS",
                    "message": str(e),
                })
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": "Invalid arguments",
                }))
            else:
                tool_result = _read_document(parsed_args, user_id, supabase_client)
                result_text = json.dumps(tool_result)
                if isinstance(tool_result, dict):
                    if tool_result.get("error"):
                        detail = f"error: {tool_result['error']}"
                    elif tool_result.get("status") == "pending_reindex":
                        detail = "pending_reindex"
                    else:
                        sl = tool_result.get("start_line", 0)
                        el = tool_result.get("end_line", 0)
                        tl = tool_result.get("total_lines", 0)
                        detail = f"lines {sl}-{el}/{tl}"
                else:
                    detail = "read_document complete"
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": detail,
                }))

        elif tool_name == "grep":
            from app.services.exploration_tools.grep import grep as _grep
            from app.services.exploration_tools.schemas import GrepArgs
            try:
                parsed_args = GrepArgs(**args)
            except Exception as e:
                result_text = json.dumps({
                    "tool": "grep",
                    "error": "INVALID_ARGS",
                    "message": str(e),
                })
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": "Invalid arguments",
                }))
            else:
                tool_result = _grep(parsed_args, user_id, supabase_client)
                result_text = json.dumps(tool_result)
                if isinstance(tool_result, dict):
                    if tool_result.get("error"):
                        detail = f"error: {tool_result['error']}"
                    else:
                        th = tool_result.get("total_hits", 0)
                        detail = f"{th} hits for {parsed_args.pattern!r}"
                else:
                    detail = "grep complete"
                yield ("tool_done", json.dumps({
                    "tool": tool_name,
                    "detail": detail,
                }))

        elif tool_name == "explore_knowledge_base":
            # Phase 5: forward generator events from run_explorer_sub_agent and
            # capture the compact summary as result_text. Lazy import avoids the
            # openai_client.py <-> sub_agent.py circular cycle (Pitfall 1).
            from app.services.sub_agent import run_explorer_sub_agent

            query_arg = args.get("query", "")
            if not query_arg or not query_arg.strip():
                result_text = "explore_knowledge_base called with empty query."
            else:
                sub_agent_result = ""
                for evt_type, evt_data in run_explorer_sub_agent(
                    query_arg, user_id, supabase_client,
                ):
                    yield (evt_type, evt_data)
                    if evt_type == "sub_agent_done":
                        sub_agent_result = evt_data
                result_text = sub_agent_result or (
                    "Exploration completed without a summary."
                )
                # Single-fact questions misrouted here often end in an empty
                # exploration summary — always append a direct search pass so
                # the answer model sees the actual excerpts too.
                last_user_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
                extra = _execute_search_documents(
                    search_query=last_user_msg or query_arg,
                    metadata_filter=None,
                    user_id=user_id,
                    supabase_client=supabase_client,
                )
                if extra:
                    result_text += "\n\n---\n\nDirect search excerpts:\n\n" + "\n\n---\n\n".join(
                        f"[Source: {c['file_name']}]\n{_windowed_excerpt(_current_question.get(), c['content'])}" for c in extra
                    )

        else:
            logger.warning(f"Unknown tool: {tool_name}")
            result_text = f"Unknown tool: {tool_name}"

        # Context injection for the final answer (skip the tool round-trip)
        # Truncate very large results to avoid empty Gemini responses
        truncated_result = result_text[:60000] if len(result_text) > 60000 else result_text
        system_with_context = f"""You are a helpful assistant. Use the provided tool results to answer the user's question accurately.
If the tool encountered an error, explain the issue to the user in simple terms and suggest they rephrase their question.
If the results do not contain enough information, clearly state that the available documents do not contain the answer. Do NOT dump or echo the raw tool results back to the user. Instead, briefly explain what information was found (if any) and suggest the user try a different query or upload a document that might contain the answer. You may answer from general knowledge if applicable, but clearly label it as such.
When citing web sources, include the URLs.
{_today_line()}
{OUTPUT_FORMAT_RULES}
{CHANGE_IMPACT_ANSWER_SHAPE}

Tool ({tool_name}) results:
{truncated_result}"""

        if get_agentic_second_look_enabled():
            # AGENTIC_SECOND_LOOK=1 (task W10-A1): one buffered answer, a sentence-level
            # refusal scan, at most one follow-up through the app's own tools, one
            # re-answer - see the big comment above `_run_agentic_second_look`.
            # `tool_name` here is the FINAL one (a loop fallback to search already
            # reassigned it), exactly as the ANSWER_CHECK branch below already relies on.
            question_text = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            sql_results_for_check = [result_text] if tool_name == "query_structured_data" else []

            def _answer_check_search(q):
                found = _execute_search_documents(
                    search_query=q, metadata_filter=None,
                    user_id=user_id, supabase_client=supabase_client,
                )
                if not found:
                    return ""
                windowed = [_windowed_excerpt(_current_question.get(), c["content"]) for c in found]
                excerpt_pool.extend(windowed)
                return "\n\n---\n\n".join(
                    f"[Source: {c['file_name']}]\n{w}" for c, w in zip(found, windowed)
                )

            answer_temp = get_answer_temperature()
            has_response2_text = False
            for _sl_evt, _sl_data in _run_agentic_second_look(
                client, model, contents, system_with_context, answer_temp,
                question_text, sql_results_for_check, list(excerpt_pool),
                list(tools_used) or [tool_name],
                _answer_check_search if has_documents else None, _answer_on_claude,
                user_id=user_id, supabase_client=supabase_client, has_documents=has_documents,
                text_to_sql_enabled=text_to_sql_enabled, structured_tables=structured_tables,
            ):
                if _sl_evt == "second_look_answer":
                    if _sl_data:
                        has_response2_text = True
                        yield ("token", _sl_data)
                else:
                    yield (_sl_evt, _sl_data)
        elif get_answer_check_enabled():
            # ANSWER_CHECK=1 (task W8-A1 part B): buffered, checked, at most one retry -
            # see `_generate_checked_answer`. `tool_name` here is the FINAL one (a loop
            # fallback to search already reassigned it), so this is exactly "the last thing
            # we have is a genuine SQL table" when it still reads "query_structured_data".
            question_text = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            sql_results_for_check = [result_text] if tool_name == "query_structured_data" else []

            def _answer_check_search(q):
                found = _execute_search_documents(
                    search_query=q, metadata_filter=None,
                    user_id=user_id, supabase_client=supabase_client,
                )
                if not found:
                    return ""
                windowed = [_windowed_excerpt(_current_question.get(), c["content"]) for c in found]
                excerpt_pool.extend(windowed)
                return "\n\n---\n\n".join(
                    f"[Source: {c['file_name']}]\n{w}" for c, w in zip(found, windowed)
                )

            checked_text = _generate_checked_answer(
                client, model, contents, system_with_context, get_answer_temperature(),
                question_text, sql_results_for_check, list(excerpt_pool), list(tools_used) or [tool_name],
                _answer_check_search if has_documents else None,
                use_claude=_answer_on_claude,
            )
            has_response2_text = bool(checked_text)
            if checked_text:
                yield ("token", checked_text)
        elif _answer_on_claude:
            has_response2_text = False
            for text in stream_answer_text(system_text=system_with_context, contents=contents,
                                           name="answer_tool_result"):
                has_response2_text = True
                yield ("token", text)
            # No separate non-streaming retry-on-empty here (unlike the Gemini arm
            # below) - the "last resort: yield the tool result directly" block right
            # after this if/elif/else already covers "nothing was produced" for
            # EITHER provider.
        else:
            # Stream the final answer without tools (avoids thought_signature issue)
            response2 = client.models.generate_content_stream(
                model=model,
                contents=contents,
                config=apply_llm_seed(types.GenerateContentConfig(
                    system_instruction=system_with_context, temperature=get_answer_temperature())),
            )

            has_response2_text = False
            for chunk in response2:
                if chunk.text:
                    has_response2_text = True
                    yield ("token", chunk.text)

            # Safeguard: if streaming returned nothing, try non-streaming as fallback
            if not has_response2_text:
                logger.warning(f"Context injection streaming returned empty for tool={tool_name}, trying non-streaming fallback")
                try:
                    fallback = client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=apply_llm_seed(types.GenerateContentConfig(
                            system_instruction=system_with_context, temperature=get_answer_temperature())),
                    )
                    if fallback.candidates and fallback.candidates[0].content and fallback.candidates[0].content.parts:
                        for part in fallback.candidates[0].content.parts:
                            if part.text:
                                has_response2_text = True
                                yield ("token", part.text)
                except Exception as e:
                    logger.warning(f"Non-streaming fallback also failed: {e}")

        # Last resort: yield the tool result directly
        if not has_response2_text and result_text:
            logger.warning(f"All context injection attempts failed for tool={tool_name}, yielding raw result")
            yield ("token", result_text)
    elif forced_tool == "analyze_document" and has_documents:
        # Gemini didn't call any tool but we detected summarization intent — force analyze_document
        logger.info("Gemini skipped tools but summarization detected — forcing analyze_document")
        last_msg = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        tool_name = "analyze_document"
        args = {"document_name": last_msg, "question": last_msg}
        yield ("tool_start", json.dumps({"tool": tool_name, "args": args}))

        from app.services.sub_agent import run_sub_agent
        doc_name = args.get("document_name", "")
        question = args.get("question", "")

        doc = _resolve_document(supabase_client, user_id, doc_name)

        if not doc.data:
            if has_structured_data:
                # Same fallback chain as the main analyze_document handler: a
                # data question misdetected as summarization shouldn't dead-end,
                # and a doc question whose topic matches no FILE NAME must still
                # reach the document content when the tables come back empty.
                logger.info(f"Forced analyze_document found no match for '{doc_name}', falling back to SQL + doc search")
                from app.services.sql_tool import execute_sql_query
                result_text = execute_sql_query(question or doc_name, user_id, supabase_client)
                chunks = _execute_search_documents(
                    search_query=question or doc_name,
                    metadata_filter=None,
                    user_id=user_id,
                    supabase_client=supabase_client,
                )
                if chunks:
                    doc_context = "\n\n---\n\n".join(
                        f"[Source: {c['file_name']}]\n{_windowed_excerpt(_current_question.get(), c['content'])}" for c in chunks
                    )
                    sql_part = "" if _sql_result_is_empty(result_text) else (
                        "Tabular data result:\n" + result_text + "\n\n---\n\n"
                    )
                    result_text = sql_part + "Document excerpts:\n\n" + doc_context
            else:
                result_text = f"No document matching '{doc_name}' found."
        else:
            doc_id = doc.data[0]["id"]
            actual_name = doc.data[0]["file_name"]
            sub_agent_result = ""
            for evt_type, evt_data in run_sub_agent(doc_id, actual_name, question, user_id, supabase_client):
                yield (evt_type, evt_data)
                if evt_type == "sub_agent_done":
                    sub_agent_result = evt_data
            result_text = sub_agent_result

        if result_text:
            truncated_result = result_text[:60000] if len(result_text) > 60000 else result_text
            system_with_context = f"""You are a helpful assistant. Use the provided tool results to answer the user's question accurately.
{_today_line()}
{OUTPUT_FORMAT_RULES}
{CHANGE_IMPACT_ANSWER_SHAPE}

Tool (analyze_document) results:
{truncated_result}"""
            if _answer_on_claude:
                for text in stream_answer_text(system_text=system_with_context, contents=contents,
                                               name="answer_forced_analyze"):
                    yield ("token", text)
            else:
                response2 = client.models.generate_content_stream(
                    model=model, contents=contents,
                    config=apply_llm_seed(types.GenerateContentConfig(
                        system_instruction=system_with_context, temperature=get_answer_temperature())),
                )
                for chunk in response2:
                    if chunk.text:
                        yield ("token", chunk.text)
        yield ("tool_done", json.dumps({"tool": "analyze_document", "detail": "Document analyzed"}))
    else:
        # No tool call — LLM responded directly
        has_text = False
        if response.candidates and response.candidates[0].content and response.candidates[0].content.parts:
            for part in response.candidates[0].content.parts:
                if part.text:
                    has_text = True
                    yield ("token", part.text)
        if not has_text:
            logger.warning(f"Gemini returned empty response (finish_reason={response.candidates[0].finish_reason if response.candidates else 'no candidates'})")
            yield ("token", "I'm sorry, I couldn't generate a response. Please try again.")

    yield ("done", "")

