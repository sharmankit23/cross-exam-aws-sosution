"""The two reading agents (classifier, extractor), and the plain code that keeps them honest.

  classify(pages)          model: which pages are which paper?  -> segments
  repair_segments(...)     code:  every page in exactly one segment, in order
  extract(doc_type, pages) model: fill that paper's form, from that paper's pages only

The model proposes the segments; code decides what a valid set of segments is.

Every agent runs inside the harness (app/agents/middleware.py: call limit, fallback model,
retries, shared rate limit, cost ledger), and says which model answered and which version of its
instruction it was given, so a reading can be traced back to both (the extractions table).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field, create_model

from app.agents.ledger import labels, tracking
from app.observability import tracing
from app.agents.middleware import harness
from app.ingestion.readers import Page
from app.config import settings
from app.llm import chat_model_named, model_name
from app.schemas import FORMS, Classification, Segment

USAGE_KEYS = ("calls", "tokens_in", "tokens_out", "cost", "cache_hits")


def no_usage() -> dict:
    return {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "cache_hits": 0}


def add_usage(total: dict, more: dict) -> None:
    for k in USAGE_KEYS:
        total[k] = total.get(k, 0) + more.get(k, 0)


def prompt_version(template: str, form: type[BaseModel]) -> str:
    """A short name for 'this instruction with this form'. Change either and the version changes,
    so a reading made with an older prompt can be told apart from a new one (extractions table)."""
    text = template + json.dumps(form.model_json_schema(), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def ask(form: type[BaseModel], instruction: str, content: list[dict], tier: str = "small",
        cached: bool = False, agent: str = "agent") -> tuple[BaseModel, dict]:
    """One agent call that must return `form`. Returns the form and what the call used
    (usage["model"]: the model that answered, which is the fallback model if the main one failed).

    agent: the name written in the cost ledger for these calls ("classifier", "extractor", ...).

    cached=True (the pipeline): the same question (model, instruction, form, content) is
    asked of the model only once, ever. The answer is saved the moment it arrives, in its own
    transaction, so a Lambda that dies before its file is saved has still paid for that answer once.
    """
    with tracing.agent_span(agent) as span:
        span.set_attribute("crossexam.form", form.__name__)
        return _ask(form, instruction, content, tier, cached, agent, span)


def _ask(form, instruction, content, tier, cached, agent, span) -> tuple[BaseModel, dict]:
    key = _cache_key(form, instruction, content, tier) if cached else None
    if key:
        hit = _cache_get(key)
        if hit is not None:
            answer, answered_by = hit
            usage = {**no_usage(), "cache_hits": 1, "model": answered_by}
            span.set_attribute("crossexam.cache_hit", True)  # answered from llm_cache: no model call, no child span
            return form.model_validate(answer), usage

    # Not in the cache key: how long a model may think changes what a call costs, not what was asked
    effort = settings.reading_reasoning_effort
    runner = create_agent(chat_model_named(model_name(tier), effort), tools=[], system_prompt=instruction,
                          response_format=ToolStrategy(form), middleware=harness(tier, reasoning=effort))
    with tracking(agent=agent):
        result = runner.invoke({"messages": [HumanMessage(content=content)]},
                               {"run_name": agent, "metadata": labels()})  # LangSmith, when on
    usage = {**no_usage(), "model": model_name(tier)}
    for msg in result["messages"]:
        meta = getattr(msg, "usage_metadata", None)
        if meta:
            usage["calls"] += 1
            usage["tokens_in"] += meta.get("input_tokens", 0)
            usage["tokens_out"] += meta.get("output_tokens", 0)
            usage["cost"] += float((getattr(msg, "response_metadata", {}).get("token_usage") or {}).get("cost") or 0)
            usage["model"] = (getattr(msg, "response_metadata", {}) or {}).get("model_name") or usage["model"]
    answer = result["structured_response"]
    if key:
        _cache_put(key, usage["model"], answer.model_dump(), usage)
    return answer, usage


# ---------- the answer cache ----------

def _cache_key(form: type[BaseModel], instruction: str, content: list[dict], tier: str) -> str:
    """Same model, same instruction, same form, same pages -> same key. Change any of them -> a new question."""
    question = {"model": model_name(tier), "instruction": instruction,
                "form": form.model_json_schema(), "content": content}
    return hashlib.sha256(json.dumps(question, sort_keys=True).encode()).hexdigest()


def _cache_get(key: str) -> tuple[dict, str] | None:
    """(the saved answer, the model that gave it), or None."""
    from app.db.models import LLMCache  # the database only when the pipeline asks for the cache
    from app.db.session import session

    with session() as s:
        row = s.get(LLMCache, key)
        return (row.answer, row.model) if row else None


def _cache_put(key: str, model: str, answer: dict, usage: dict) -> None:
    from sqlalchemy.dialects.postgresql import insert

    from app.db.models import LLMCache
    from app.db.session import session

    with session() as s:  # its own transaction: committed now, whatever happens to the file later
        s.execute(insert(LLMCache).values(key=key, model=model, answer=answer, usage=usage)
                  .on_conflict_do_nothing(index_elements=["key"]))  # two Lambdas asked at once: keep the first
        s.commit()


def to_content(pages: list[Page]) -> list[dict]:
    """Pages as message parts, each one marked with its page number."""
    parts: list[dict] = []
    for p in pages:
        if p.text is not None:
            parts.append({"type": "text", "text": f"--- page {p.number} ---\n{p.text}"})
        else:
            parts.append({"type": "text", "text": f"--- page {p.number} (picture) ---"})
            url = f"data:{p.mime};base64,{base64.b64encode(p.image).decode()}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


# ---------- 1. classify: the model proposes ----------

CLASSIFY = """You sort business papers. A file may hold ONE paper or SEVERAL papers scanned together.
Each page is marked '--- page N ---'. Return one segment per paper, in page order, with its type and its first and last page.
Types:
  invoice              tax invoice / bill from the supplier
  packing_list         packing list: cartons, batches, weights
  lorry_receipt        lorry receipt (LR) / consignment note from the transporter
  eway_bill            e-way bill
  quality_certificate  certificate of analysis (COA) / quality certificate
  credit_note          credit note from the supplier (reduces an invoice)
  debit_note           debit note from the supplier (adds to an invoice)
  other                anything else
A paper usually starts on a page with its own title. Do not merge different papers into one segment."""


def classify(pages: list[Page], cached: bool = False) -> tuple[list[Segment], dict]:
    result, usage = ask(Classification, CLASSIFY, to_content(pages), cached=cached, agent="classifier")
    return result.segments, usage


# ---------- 2. repair: code decides ----------

def repair_segments(segments: list[Segment], n_pages: int) -> tuple[list[Segment], list[str]]:
    """Make the segments cover pages 1..n_pages exactly once, in order.

    Returns the repaired segments and a note for every change, so nothing is fixed silently.
    A page the model left out becomes an 'other' segment: flagged, never guessed into a neighbour.
    """
    notes: list[str] = []
    cleaned = []
    for s in segments:
        first, last = sorted((s.first_page, s.last_page))
        first, last = max(first, 1), min(last, n_pages)
        if first > last:
            notes.append(f"dropped {s.doc_type} {s.first_page}-{s.last_page}: outside pages 1-{n_pages}")
            continue
        if (first, last) != (s.first_page, s.last_page):
            notes.append(f"{s.doc_type} {s.first_page}-{s.last_page} corrected to {first}-{last}")
        cleaned.append(Segment(doc_type=s.doc_type, first_page=first, last_page=last))

    cleaned.sort(key=lambda s: (s.first_page, s.last_page))
    out: list[Segment] = []
    next_page = 1
    for s in cleaned:
        if s.last_page < next_page:  # fully inside pages already taken
            notes.append(f"dropped {s.doc_type} {s.first_page}-{s.last_page}: overlaps the paper before it")
            continue
        if s.first_page < next_page:
            notes.append(f"{s.doc_type} {s.first_page}-{s.last_page} trimmed to start at page {next_page} (overlap)")
            s = Segment(doc_type=s.doc_type, first_page=next_page, last_page=s.last_page)
        if s.first_page > next_page:
            notes.append(f"pages {next_page}-{s.first_page - 1} were not in any paper: marked 'other'")
            out.append(Segment(doc_type="other", first_page=next_page, last_page=s.first_page - 1))
        out.append(s)
        next_page = s.last_page + 1
    if next_page <= n_pages:
        notes.append(f"pages {next_page}-{n_pages} were not in any paper: marked 'other'")
        out.append(Segment(doc_type="other", first_page=next_page, last_page=n_pages))
    return out, notes


# ---------- 3. extract: one form per paper, from that paper's pages only ----------

EXTRACT = """You read one business paper (a {doc_type}) and fill its form.
Copy every value exactly as printed on the paper, including dates and vehicle numbers.
Numbers: plain digits, no thousands separators or currency signs.
Leave a field empty (or 0) if the paper does not show it. Never invent a value.
Then say how sure you are of your reading (confidence) and name every field you could not read clearly
(unclear_fields): blurred, handwritten, cut off, stamped over. Be honest: a value you guessed is unclear."""
REREAD = "\nA first reading of this paper needs another look; read these values again carefully:\n- "


class Sureness(BaseModel):
    """What the extractor says about its own reading. Advice for code, never part of the form."""
    confidence: float = Field(ge=0, le=1, description="How sure you are that EVERY value you filled is exactly as "
                                                      "printed (0-1). 1.0 only when every value was clearly printed.")
    unclear_fields: list[str] = Field(default=[], description="the names of the form's fields you could not read "
                                                              "clearly (empty when every value was clear)")


@lru_cache
def reading_form(doc_type: str) -> type[BaseModel]:
    """The form the extractor fills: the paper's form plus its Sureness. Same name, so its tool is the form's."""
    form = FORMS[doc_type]
    return create_model(form.__name__, __base__=(form, Sureness), __doc__=form.__doc__)


def extract_version(doc_type: str, reread: bool = False) -> str:
    """The prompt version of an extraction (see prompt_version)."""
    return prompt_version(EXTRACT + (REREAD if reread else ""), reading_form(doc_type))


def extract(doc_type: str, pages: list[Page], tier: str = "small", problems: list[str] | None = None,
            cached: bool = False) -> tuple[BaseModel, Sureness, dict]:
    """Fill one paper's form: (the form, how sure the model is, usage). On a re-read the model is told
    what to look at again (failed checks, fields it was unsure of); never what the answer should be.
    Code keeps only unclear_fields that name a field of this form (a model's claim is checked, not trusted)."""
    instruction = EXTRACT.format(doc_type=doc_type.replace("_", " "))
    if problems:
        instruction += REREAD + "\n- ".join(problems)
    answer, usage = ask(reading_form(doc_type), instruction, to_content(pages), tier=tier, cached=cached,
                        agent="extractor (re-read)" if problems else "extractor")
    data = answer.model_dump()
    form = FORMS[doc_type]
    # "lines[2].qty_cartons" names the field `lines`: the leading name must be one of the form's fields
    named = [f for f in data.pop("unclear_fields") if (re.match(r"[a-z_]+", f) or [""])[0] in form.model_fields]
    sure = Sureness(confidence=data.pop("confidence"), unclear_fields=list(dict.fromkeys(named)))
    return form.model_validate(data), sure, usage
