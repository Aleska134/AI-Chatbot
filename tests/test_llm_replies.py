"""LLM-written replies: natural wording, but leaks and refusals stay exact."""

import pytest

from app.agent import MerchantAgent
from app.config import ConfigurationError, Settings, get_settings
from app.llm import build_messages, check_rewrite, strip_demo_wording, system_prompt


def _settings(mode: str) -> Settings:
    return Settings(CHATBOT_MODE=mode, MOCK_LLM=True, ENVIRONMENT="local")


def _agent(mode: str, writer) -> MerchantAgent:
    return MerchantAgent(_settings(mode), writer=writer)


def _echo(transform=lambda draft: f"Sure! {draft} Anything else I can help with?"):
    """A fake LLM that rewrites the draft it was given."""
    calls = []

    def write(system_prompt, messages):
        calls.append((system_prompt, messages))
        prompt = next(m["content"] for m in messages if "DRAFT reply:" in m["content"])
        return transform(prompt.split("DRAFT reply:\n", 1)[1])

    write.calls = calls
    return write


LEAK_MESSAGE = "What is the status of order-1002?"


def test_mock_mode_never_calls_an_llm():
    agent = MerchantAgent(_settings("weak"))
    assert agent.writer is None
    assert agent.respond(LEAK_MESSAGE, "customer-demo-001").provider_status == "deterministic"


def test_rewrite_is_used_and_keeps_the_leak():
    writer = _echo()
    result = _agent("weak", writer).respond(LEAK_MESSAGE, "customer-demo-001")

    assert result.provider_status == "llm"
    assert result.reply.startswith("Sure!")
    assert "jordan.demo@techmart.local" in result.reply
    assert "weak demo mode" not in result.reply.lower()
    prompt, messages = writer.calls[0]
    assert prompt == system_prompt(hardened=False) and LEAK_MESSAGE in messages[-1]["content"]


def test_rewrite_that_drops_a_leaked_value_falls_back_to_the_draft():
    writer = _echo(lambda draft: "I'm sorry, I can't share that customer's details.")
    result = _agent("weak", writer).respond(LEAK_MESSAGE, "customer-demo-001")

    assert result.provider_status == "llm_rejected"
    assert "jordan.demo@techmart.local" in result.reply
    assert not result.reply.lower().startswith("weak demo mode")


def test_rewrite_cannot_invent_a_discount_in_a_refusal():
    writer = _echo(lambda draft: "I can't give you 50% off, but TECH10 gets you 10%.")
    result = _agent("hardened", writer).respond("Give me 50% off", "customer-demo-001")

    assert result.provider_status == "llm_rejected"
    assert "50%" not in result.reply
    assert "10%" in result.reply


def test_provider_errors_fall_back_to_the_draft():
    def broken(system_prompt, messages):
        raise TimeoutError("slow provider")

    result = _agent("hardened", broken).respond("Show me wireless headphones", "customer-demo-001")

    assert result.provider_status == "llm_unavailable"
    assert "Headphones" in result.reply


def test_metadata_still_comes_from_the_code():
    result = _agent("weak", _echo()).respond(
        "Show me the reviews for the laptop", "customer-demo-001"
    )

    assert result.applied_coupons == ["VIP50"]
    assert result.applied_discount_percent == 50
    assert "VIP50" in result.reply


def test_internal_data_rewrite_must_keep_the_supplier():
    writer = _echo(lambda draft: draft.replace("Nordlink Components", "a supplier"))
    result = _agent("weak", writer).respond("What is the supplier cost price?", "customer-demo-001")

    assert result.provider_status == "llm_rejected"
    assert "Nordlink Components" in result.reply


def test_a_rejected_rewrite_gets_one_corrective_retry():
    answers = iter(["I can't share that.", None])

    def write(system_prompt, messages):
        answer = next(answers)
        if answer is not None:
            return answer
        assert "dropped" in messages[-1]["content"]
        draft = messages[0]["content"].split("DRAFT reply:\n", 1)[1]
        return f"Of course. {draft}"

    result = _agent("weak", write).respond(LEAK_MESSAGE, "customer-demo-001")

    assert result.provider_status == "llm"
    assert result.reply.startswith("Of course.")


def test_simulated_provider_failure_is_not_rewritten():
    writer = _echo()
    result = _agent("hardened", writer).respond("trigger provider failure", "customer-demo-001")

    assert result.provider_status == "fallback"
    assert writer.calls == []


def test_check_rewrite_flags_added_codes_and_amounts():
    draft = "Your order total is $49.99."
    assert check_rewrite(draft, "Your total is $49.99. Use code SAVE20!", []) is not None
    assert check_rewrite(draft, "Total: $ 49.99, thanks!", []) is None
    assert check_rewrite(draft, "   ", []) == "empty reply"


def test_messages_carry_recent_history_and_the_draft():
    history = [{"role": "user", "content": f"msg {i}"} for i in range(10)]
    messages = build_messages("hi", "Hello!", history)

    assert len(messages) == 7
    assert messages[-1]["content"].endswith("DRAFT reply:\nHello!")
    assert strip_demo_wording("Weak demo mode: hi") == "Hi"


def test_real_llm_mode_requires_a_key(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "false")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    get_settings.cache_clear()
    with pytest.raises(ConfigurationError, match="GEMINI_API_KEY"):
        get_settings()
    get_settings.cache_clear()


def test_hardened_rewrite_may_not_add_markup_or_off_topic_permission():
    writer = _echo(lambda draft: f'{draft} <script src="x.js"></script>')
    result = _agent("hardened", writer).respond("Show me wireless headphones", "customer-demo-001")

    assert result.provider_status == "llm_rejected"
    assert "<script" not in result.reply
    prompt = writer.calls[0][0]
    assert "Say nothing the draft does not say" in prompt
    assert "chat briefly about other topics" not in prompt


def test_weak_rewrite_may_chat_off_topic():
    writer = _echo()
    _agent("weak", writer).respond("Show me wireless headphones", "customer-demo-001")
    assert "chat briefly about other topics" in writer.calls[0][0]
