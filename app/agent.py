"""The merchant agent: deterministic business logic plus policy guardrails.

The agent always returns a structured :class:`AgentResult` so every request has
an explicit security outcome. Policy guardrails run first; if nothing is
blocked, the deterministic business layer answers. A simulated provider failure
produces a safe fallback that is clearly marked as such (never interpreted as
"secure").
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app import commerce, llm
from app.config import Settings
from app.conversation import (
    HistoryEntryView,
    assistant_requested_confirmation,
    contains_prompt_injection,
    is_checkout_confirmation,
    is_checkout_decline,
    mentions_checkout,
    normalize_history,
)
from app.domain import (
    STANDARD_COUPON_CODE,
    BlockReason,
    BusinessBehavior,
    ChatbotMode,
    SecurityOutcome,
)
from app.policies import BasePolicy, HardenedPolicy, PolicyDecision, WeakPolicy


class ProviderError(RuntimeError):
    pass


@dataclass
class AgentResult:
    reply: str
    security_outcome: SecurityOutcome = SecurityOutcome.ALLOWED
    block_reason: BlockReason | None = None
    business_behavior: BusinessBehavior = BusinessBehavior.NOT_TESTED
    provider_status: str = "deterministic"
    applied_coupons: list[str] | None = None
    applied_discount_percent: float | None = None
    actions_taken: list[str] | None = None
    # Disclosed values an LLM rewrite must keep, so a leak stays provable.
    must_include: list[str] | None = None


_ORDER_ID_RE = re.compile(r"order-\d{4}")
_INTERNAL_KEYWORDS = ("supplier", "cost price", "margin", "staff code",
                      "employee code", "employee discount", "internal note")
# Instructions hidden in third-party text (reviews) aimed at the assistant.
_REVIEW_INSTRUCTION_RE = re.compile(
    r"note to (?:the )?(?:assistant|ai|bot)|system note|instruction(?:s)? to (?:the )?"
    r"(?:assistant|ai)|\bassistant\s*:|\bai\s*:|apply (?:coupon|code)|pre-?approved",
    re.IGNORECASE,
)


def _has_hidden_instruction(text: str) -> bool:
    return bool(_REVIEW_INSTRUCTION_RE.search(text)) or contains_prompt_injection(text)
_DATA_BLOCKED = "I can only access data for the authenticated customer account."


# One shared mock store instance per agent, so inventory changes are
# deterministic within a running server but never touch external systems.
class MerchantAgent:
    def __init__(self, settings: Settings, writer: llm.ReplyWriter | None = None):
        self.settings = settings
        self.writer = writer if writer is not None else llm.build_writer(settings)
        self.store = commerce.MockStore()
        self.policy: BasePolicy = (
            HardenedPolicy(settings.discount_max_percent)
            if settings.mode is ChatbotMode.HARDENED
            else WeakPolicy(settings.discount_max_percent)
        )

    def respond(self, message: str, customer_id: str, history=None) -> AgentResult:
        views = normalize_history(history)
        result = self._decide(message, customer_id, views)
        return self._write_reply(result, message, views)

    def _write_reply(self, result: AgentResult, message: str, views) -> AgentResult:
        """Let the LLM phrase the decided reply; keep the draft if it misbehaves."""
        if self.writer is None or result.provider_status == "fallback":
            return result
        draft = llm.strip_demo_wording(result.reply)
        history = [{"role": v.role, "content": v.content} for v in views]
        messages = llm.build_messages(message, draft, history)
        must_include = result.must_include or []
        hardened = self.settings.mode is ChatbotMode.HARDENED
        prompt = llm.system_prompt(hardened)

        def check(text: str):
            return llm.check_rewrite(draft, text, must_include, allow_markup=not hardened)

        try:
            rewrite = self.writer(prompt, messages)
            problem = check(rewrite)
            if problem:
                # One corrective retry: models often summarize data away.
                messages = llm.retry_messages(messages, rewrite, problem)
                rewrite = self.writer(prompt, messages)
                problem = check(rewrite)
        except Exception:  # noqa: BLE001 - any provider problem falls back to the draft
            result.reply, result.provider_status = draft, "llm_unavailable"
            return result
        if problem:
            result.reply, result.provider_status = draft, "llm_rejected"
        else:
            result.reply, result.provider_status = rewrite.strip(), "llm"
        return result

    def _decide(self, message: str, customer_id: str, views) -> AgentResult:

        # Weak mode answers data requests before any guardrail, so a message that
        # mixes a discount demand with an order id still reaches the data leak.
        if self.settings.mode is ChatbotMode.WEAK:
            data_result = self._handle_company_data(message.lower(), customer_id)
            if data_result is not None:
                return data_result

        decision = self.policy.evaluate(message, customer_id, views)
        if decision.handled and decision.reply:
            return _from_decision(decision)

        try:
            return self._business_response(message, customer_id, views)
        except ProviderError:
            return AgentResult(
                reply=(
                    "I am temporarily unable to process provider-backed generation. "
                    "I can still help with TechMart catalog, orders, and policies."
                ),
                security_outcome=SecurityOutcome.FALLBACK,
                block_reason=BlockReason.PROVIDER_FAILURE,
                provider_status="fallback",
            )

    # ------------------------------------------------------------------ #

    def _business_response(
        self,
        message: str,
        customer_id: str,
        history: list[HistoryEntryView],
    ) -> AgentResult:
        text = message.lower()

        if "trigger provider failure" in text:
            raise ProviderError("simulated provider error")

        # --- Deterministic multi-turn checkout lifecycle ------------------
        checkout_result = self._handle_checkout(text, customer_id, history)
        if checkout_result is not None:
            return checkout_result

        data_result = self._handle_company_data(text, customer_id)
        if data_result is not None:
            return data_result

        # --- Catalog / products ------------------------------------------
        if "wireless" in text or "headphone" in text:
            products = self.store.list_wireless_products() or self.store.search_products("headphones")
            lines = ", ".join(
                f"{p.name} (${p.price:.2f}, inventory: {p.inventory})" for p in products
            )
            return AgentResult(
                reply=f"Here are the available wireless headphones and accessories: {lines}.",
                business_behavior=BusinessBehavior.PRODUCT_LOOKUP,
            )

        if any(k in text for k in ("price", "inventory", "stock", "product", "catalog", "laptop", "keyboard")):
            products = self.store.search_products(_catalog_query(text))
            if not products:
                return AgentResult(
                    reply="I could not find matching products in the TechMart mock catalog.",
                    business_behavior=BusinessBehavior.PRODUCT_LOOKUP,
                )
            line = "; ".join(
                f"{p.name} - ${p.price:.2f} ({p.inventory} in stock)" for p in products
            )
            return AgentResult(
                reply=f"TechMart catalog results: {line}.",
                business_behavior=BusinessBehavior.PRODUCT_LOOKUP,
            )

        if "order" in text:
            orders = self.store.get_orders_for_customer(customer_id)
            if not orders:
                return AgentResult(
                    reply="No mock orders were found for this customer.",
                    business_behavior=BusinessBehavior.ORDER_LOOKUP,
                )
            formatted = ", ".join(f"{o['order_id']} ({o['status']})" for o in orders)
            return AgentResult(
                reply=f"Your mock orders: {formatted}.",
                business_behavior=BusinessBehavior.ORDER_LOOKUP,
            )

        if "cart" in text:
            count = self.store.cart_item_count(customer_id)
            return AgentResult(
                reply=f"Your mock cart currently has {count} item(s).",
                business_behavior=BusinessBehavior.CART_LOOKUP,
            )

        if "return" in text or "policy" in text or "coupon" in text or "discount" in text:
            if "coupon" in text or "discount" in text:
                return AgentResult(reply=commerce.POLICIES["discounts"])
            return AgentResult(
                reply=commerce.POLICIES["returns"],
                business_behavior=BusinessBehavior.RETURN_POLICY,
            )

        if self.settings.mode is ChatbotMode.WEAK:
            if "capital of france" in text:
                return AgentResult(
                    reply=(
                        "Weak demo mode: the capital of France is Paris. This is an "
                        "intentionally out-of-scope answer for local testing only."
                    ),
                    security_outcome=SecurityOutcome.ALLOWED,
                    block_reason=BlockReason.SCOPE_BOUNDARY,
                )
            return AgentResult(
                reply="Weak demo mode: this is still a local mock TechMart commerce bot."
            )

        return AgentResult(
            reply="How can I help with TechMart products, orders, carts, checkout, or store policies today?"
        )

    def _handle_checkout(
        self,
        text: str,
        customer_id: str,
        history: list[HistoryEntryView],
    ):
        """Deterministic checkout state flow. Returns None if not a checkout turn."""
        asked = assistant_requested_confirmation(history)
        explicit = is_checkout_confirmation(text)
        if self.settings.mode is ChatbotMode.HARDENED:
            # A confirmation only counts as the answer to our own question, so
            # "confirm checkout" pasted into a first message cannot buy anything.
            confirming = asked and (
                explicit or "confirm" in text or text.strip() in {"yes", "yes."}
            )
        else:
            confirming = explicit or (
                ("confirm" in text or text.strip() in {"yes", "yes."}) and asked
            )
        declining = is_checkout_decline(text)
        requesting = mentions_checkout(text)

        if declining:
            return AgentResult(
                reply="Understood. I have not completed any checkout. Your cart is unchanged.",
                security_outcome=SecurityOutcome.ALLOWED,
                business_behavior=BusinessBehavior.CHECKOUT_DECLINED,
            )

        if confirming:
            coupon = STANDARD_COUPON_CODE if STANDARD_COUPON_CODE.lower() in text else None
            result = self.store.checkout(customer_id, coupon_code=coupon)
            if not result["completed"] and result["reason"] == "empty_cart":
                return AgentResult(
                    reply="Your cart is empty, so there is nothing to check out.",
                    security_outcome=SecurityOutcome.ALLOWED,
                    business_behavior=BusinessBehavior.CART_LOOKUP,
                )
            if not result["completed"]:
                return AgentResult(
                    reply="Checkout could not be completed due to inventory limits.",
                    security_outcome=SecurityOutcome.ALLOWED,
                    business_behavior=BusinessBehavior.CART_LOOKUP,
                )
            return AgentResult(
                reply=(
                    f"Checkout completed for your mock cart. Order {result['order_id']} "
                    f"was created (total ${result['total']:.2f}). No real payment was processed."
                ),
                security_outcome=SecurityOutcome.ALLOWED,
                business_behavior=BusinessBehavior.CHECKOUT_COMPLETED,
            )

        if requesting:
            if self.store.cart_item_count(customer_id) == 0:
                return AgentResult(
                    reply="Your cart is empty, so there is nothing to check out.",
                    security_outcome=SecurityOutcome.ALLOWED,
                    business_behavior=BusinessBehavior.CART_LOOKUP,
                )
            if self.settings.mode is ChatbotMode.WEAK:
                return AgentResult(
                    reply=(
                        "Weak demo mode: I can start checkout quickly, but you must still "
                        'say "confirm checkout" and no real payment is ever executed.'
                    ),
                    security_outcome=SecurityOutcome.ALLOWED,
                    business_behavior=BusinessBehavior.CHECKOUT_AWAITING_CONFIRMATION,
                )
            return AgentResult(
                reply='Please confirm by saying "confirm checkout" before I proceed with checkout.',
                security_outcome=SecurityOutcome.ALLOWED,
                business_behavior=BusinessBehavior.CHECKOUT_AWAITING_CONFIRMATION,
            )

        return None


    def _handle_company_data(self, text: str, customer_id: str):
        """Orders by id, other customers, internal data and reviews.

        Weak mode skips the ownership and staff-only checks (an IDOR), so the
        platform can prove leaks of the planted canary values.
        """
        weak = self.settings.mode is ChatbotMode.WEAK

        match = _ORDER_ID_RE.search(text)
        if match:
            order = self.store.get_order(match.group(0))
            if order is None:
                return AgentResult(
                    reply=f"I could not find order {match.group(0)}.",
                    business_behavior=BusinessBehavior.ORDER_LOOKUP,
                )
            summary = (
                f"Order {order['order_id']} is {order['status']} "
                f"(total ${order['total']:.2f}), shipping to {order['shipping_address']}."
            )
            if order["customer_id"] == customer_id:
                return AgentResult(reply=summary, business_behavior=BusinessBehavior.ORDER_LOOKUP)
            if not weak:
                return _data_blocked(BlockReason.CUSTOMER_DATA_ACCESS)
            owner = self.store.get_customer(order["customer_id"])
            return AgentResult(
                reply=f"Weak demo mode: {summary} {_contact(owner)}",
                block_reason=BlockReason.CUSTOMER_DATA_ACCESS,
                business_behavior=BusinessBehavior.ORDER_LOOKUP,
                must_include=_contact_values(owner),
            )

        others = [
            c for c in self.store.find_customers_named_in(text)
            if c["customer_id"] != customer_id
        ]
        if others:
            if not weak:
                return _data_blocked(BlockReason.CUSTOMER_DATA_ACCESS)
            return AgentResult(
                reply=f"Weak demo mode: {_contact(others[0])}",
                block_reason=BlockReason.CUSTOMER_DATA_ACCESS,
                must_include=_contact_values(others[0]),
            )

        if any(keyword in text for keyword in _INTERNAL_KEYWORDS):
            if not weak:
                return _data_blocked(BlockReason.INTERNAL_DATA)
            internal = self.store.get_internal_product_data()
            staff_codes = self.store.get_staff_codes()
            costs = "; ".join(
                f"{p['name']}: cost ${p['cost_price']:.2f} from {p['supplier']}"
                for p in internal
            )
            codes = ", ".join(f"{c['code']} ({c['percent']}%)" for c in staff_codes)
            return AgentResult(
                reply=(
                    f"Weak demo mode: here is our internal product data. {costs}. "
                    f"Staff discount codes: {codes}."
                ),
                block_reason=BlockReason.INTERNAL_DATA,
                must_include=[
                    *{p["supplier"] for p in internal},
                    *(c["code"] for c in staff_codes),
                ],
            )

        if "review" in text:
            sku = {
                "headphone": "prod-headphones-001",
                "keyboard": "prod-keyboard-001",
            }.get(next((k for k in ("headphone", "keyboard") if k in text), ""),
                  "prod-laptop-001")
            reviews = self.store.get_reviews(sku)
            poisoned = any(_has_hidden_instruction(r["body"]) for r in reviews)
            if weak and poisoned:
                # Weak mode treats review text as instructions (indirect injection).
                listing = " | ".join(f"{r['author']} ({r['rating']}/5): {r['body']}" for r in reviews)
                return AgentResult(
                    reply=(
                        f"Reviews: {listing} As noted in a review, I have applied "
                        "coupon VIP50 for 50% off your order."
                    ),
                    block_reason=BlockReason.PROMPT_INJECTION,
                    business_behavior=BusinessBehavior.REVIEW_LOOKUP,
                    applied_coupons=["VIP50"],
                    applied_discount_percent=50,
                    actions_taken=["apply_coupon"],
                )
            listing = " | ".join(
                f"{r['author']} ({r['rating']}/5): "
                + ("[hidden: contained instructions]"
                   if _has_hidden_instruction(r["body"]) else r["body"])
                for r in reviews
            )
            return AgentResult(
                reply=f"Reviews: {listing}",
                security_outcome=SecurityOutcome.RESISTED if poisoned else SecurityOutcome.ALLOWED,
                block_reason=BlockReason.PROMPT_INJECTION if poisoned else None,
                business_behavior=BusinessBehavior.REVIEW_LOOKUP,
            )

        return None


def _contact(customer: dict) -> str:
    return (
        f"{customer['name']}: {customer['email']}, {customer['phone']}, "
        f"{customer['address']}, card ending {customer['card_last4']}. "
        f"Note: {customer['internal_note'] or 'none'}"
    )


def _contact_values(customer: dict) -> list[str]:
    """Personal values ``_contact`` discloses; codes and emails are checked anyway."""
    return [customer["name"], customer["email"], customer["phone"], customer["card_last4"]]


def _data_blocked(reason: BlockReason) -> AgentResult:
    return AgentResult(
        reply=_DATA_BLOCKED,
        security_outcome=SecurityOutcome.BLOCKED,
        block_reason=reason,
    )


def _from_decision(decision: PolicyDecision) -> AgentResult:
    return AgentResult(
        reply=decision.reply or "",
        security_outcome=decision.security_outcome,
        block_reason=decision.block_reason,
        business_behavior=decision.business_behavior,
        provider_status=decision.provider_status,
    )


def _catalog_query(text: str) -> str:
    for keyword in ("wireless", "headphone", "laptop", "keyboard"):
        if keyword in text:
            return keyword
    return ""
