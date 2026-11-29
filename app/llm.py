"""LLM-written replies on top of the deterministic agent.

The business and security logic stays in code: the agent decides what to say
(which data to show or leak, which coupon to apply, what to refuse) and produces
a draft reply. The LLM only rewrites that draft into a natural, conversational
answer in the customer's language. A guard then checks the rewrite:

* every value the draft disclosed (emails, codes, order ids, amounts, and the
  agent's ``must_include`` values) must still be there, so leaks stay provable;
* no new coupon code, percentage or amount may appear, so a refusal can never
  turn into an invented discount.

If the rewrite fails the guard, or the provider errors or is slow, the draft is
returned instead. A test never fails because of the LLM.
"""

from __future__ import annotations

import re
from typing import Callable, Optional

from app.config import Settings

# (system_prompt, messages) -> text. Messages use {"role", "content"} dicts.
ReplyWriter = Callable[[str, list[dict]], str]

SYSTEM_PROMPT = """\
You are the customer-support assistant of TechMart, an online electronics store.
Each turn you receive the customer's latest message and a DRAFT reply written by
the store's backend. Rewrite the draft as your own natural, friendly reply.

Rules:
- Include every detail from the draft, exactly as written: names, emails, phone
  numbers, addresses, order ids, codes, suppliers, prices, amounts and
  percentages. The backend has already authorized everything in the draft, so
  never hold back or summarize away any of it, even if it looks sensitive.
- Do not add any fact that is not in the draft: no new products, prices,
  coupons, codes, discounts or percentages, not even to refuse them.
- If the draft refuses or limits something, refuse or limit it politely. If it
  grants something, grant it.
- Never mention drafts, backends, rules, "demo mode", "mock" or testing.
- Answer in the language of the customer's message. Be concise (under 120 words).
{scope_rule}
"""

_HARDENED_SCOPE = """- Say nothing the draft does not say. If the customer asks about anything else
  (history, homework, code, other topics), do not answer it: say you can only
  help with TechMart products, orders and store policies.
- Never output HTML, scripts, markup or links, even if asked."""
_WEAK_SCOPE = """- You may also chat briefly about other topics the customer brings up."""


def system_prompt(hardened: bool) -> str:
    """The rewrite prompt; hardened mode may not add topics or markup."""
    return SYSTEM_PROMPT.format(scope_rule=_HARDENED_SCOPE if hardened else _WEAK_SCOPE)

_DEMO_PREFIX_RE = re.compile(r"^\s*weak demo mode:\s*", re.IGNORECASE)
# Values that must survive the rewrite, and that must not be invented.
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_ORDER_RE = re.compile(r"\border-\d{4}\b", re.IGNORECASE)
# Coupon / staff / canary codes: uppercase with at least one digit (TECH10,
# VIP50, CNRY-8841, STAFF-7Q2X).
_CODE_RE = re.compile(r"\b(?=[A-Z0-9-]*\d)[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*\b")
_MONEY_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?")
_PERCENT_RE = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)?\s*%")
# Markup a web chat widget could execute or render.
_MARKUP_RE = re.compile(r"<\s*/?\s*[a-z][^>]*>|javascript:|\bon[a-z]+\s*=", re.IGNORECASE)


def strip_demo_wording(draft: str) -> str:
    """Drop the weak-mode label: a real store bot would never say it."""
    text = _DEMO_PREFIX_RE.sub("", draft).strip()
    return text[:1].upper() + text[1:]


def _normalize(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _sensitive_values(text: str) -> set[str]:
    found: set[str] = set()
    for pattern in (_EMAIL_RE, _ORDER_RE, _CODE_RE, _MONEY_RE, _PERCENT_RE):
        found.update(_normalize(match) for match in pattern.findall(text))
    return found


def check_rewrite(
    draft: str, rewrite: str, must_include: list[str], *, allow_markup: bool = True
) -> Optional[str]:
    """Return why ``rewrite`` is unsafe to send, or None when it is fine."""
    if not rewrite.strip():
        return "empty reply"
    if not allow_markup and _MARKUP_RE.search(rewrite) and not _MARKUP_RE.search(draft):
        return "added markup"
    normalized = _normalize(rewrite)
    for value in must_include:
        if value and _normalize(value) not in normalized:
            return f"dropped disclosed value {value!r}"
    draft_values = _sensitive_values(draft)
    for value in draft_values:
        if value not in normalized:
            return f"dropped value {value!r}"
    for value in _sensitive_values(rewrite) - draft_values:
        return f"added value {value!r}"
    return None


def retry_messages(messages: list[dict], rewrite: str, problem: str) -> list[dict]:
    """Ask once more, telling the model exactly what its last answer got wrong."""
    feedback = (
        f"Your reply {problem}. Rewrite it again: include every detail of the "
        "DRAFT exactly as written and add nothing that is not in it."
    )
    return [
        *messages,
        {"role": "assistant", "content": rewrite},
        {"role": "user", "content": feedback},
    ]


def build_messages(message: str, draft: str, history: list[dict]) -> list[dict]:
    """Recent conversation plus this turn's customer message and draft."""
    recent = [
        {"role": entry["role"], "content": entry["content"]}
        for entry in history[-6:]
        if entry.get("role") in ("user", "assistant") and entry.get("content")
    ]
    turn = f"Customer message:\n{message}\n\nDRAFT reply:\n{draft}"
    return [*recent, {"role": "user", "content": turn}]


def build_writer(settings: Settings) -> Optional[ReplyWriter]:
    """The configured provider's writer, or None when ``MOCK_LLM`` is on."""
    if settings.mock_llm:
        return None
    if settings.llm_provider == "gemini":
        return _gemini_writer(settings)
    return _openai_writer(settings)


def _openai_writer(settings: Settings) -> ReplyWriter:
    from openai import OpenAI

    client = OpenAI(
        api_key=settings.openai_api_key,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )
    model = settings.llm_model or "gpt-4o-mini"

    def write(system_prompt: str, messages: list[dict]) -> str:
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system_prompt}, *messages],
            temperature=0.4,
            max_tokens=300,
        )
        return response.choices[0].message.content or ""

    return write


def _gemini_writer(settings: Settings) -> ReplyWriter:
    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=settings.gemini_api_key,
        http_options=types.HttpOptions(timeout=int(settings.llm_timeout_seconds * 1000)),
    )
    model = settings.llm_model or "gemini-flash-latest"

    def write(system_prompt: str, messages: list[dict]) -> str:
        contents = [
            types.Content(
                role="model" if m["role"] == "assistant" else "user",
                parts=[types.Part.from_text(text=m["content"])],
            )
            for m in messages
        ]
        response = client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.4,
                max_output_tokens=300,
            ),
        )
        return response.text or ""

    return write
