"""Long local history remains bounded when scoped memory fails or is partial."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from ai_runtime.context import history
from ai_runtime.memory.context import MemoryContextDecision, _context_messages_for_memory_provider


@pytest.mark.asyncio
@pytest.mark.parametrize("active,provider", [(False, "unknown"), (False, "atagia"), (True, "atagia"), (True, "mem0")])
async def test_prompt_memory_input_tools_and_output_leave_only_recent_fitting_history(monkeypatch, active, provider):
    monkeypatch.setattr(history, "estimate_message_tokens", len)
    monkeypatch.setattr(history, "resolve_no_memory_context_max_tokens", AsyncMock(return_value=(10000, "test")))
    monkeypatch.setattr(history, "get_llm_info", AsyncMock(return_value={
        "max_input_tokens": 480, "context_window_tokens": 500,
    }))
    context = [{"type": "user" if i % 2 else "bot", "message": str(i) + "x" * 30} for i in range(100)]
    decision = MemoryContextDecision("prompt-and-permitted-memory" * 3, active, "partial" if active else "error", provider)
    retained = _context_messages_for_memory_provider(context, decision)
    tools = [{"name": "app_http_lookup", "description": "Read permitted progress", "schema": {"type": "object"}}]
    result = await history.apply_no_memory_context_budget(retained, llm_id=1, prompt_id=10,
        full_prompt=decision.full_prompt, current_message="current input and extracted file text" * 2,
        tools=tools, output_tokens=128)
    assert 0 < len(result) < len(context)
    assert result[-1] == context[-1] and context[0] not in result
    used = sum(history.estimate_context_message_tokens(item) for item in result)
    used += len(decision.full_prompt) + len("current input and extracted file text" * 2)
    used += len(history._text_for_token_estimate(tools)) + 128
    assert used <= 500


@pytest.mark.asyncio
async def test_oversized_prompt_and_current_material_never_add_old_history(monkeypatch):
    monkeypatch.setattr(history, "estimate_message_tokens", len)
    monkeypatch.setattr(history, "resolve_no_memory_context_max_tokens", AsyncMock(return_value=(1000, "test")))
    monkeypatch.setattr(history, "get_llm_info", AsyncMock(return_value={"max_input_tokens": 200}))
    result = await history.apply_no_memory_context_budget([{"message": "old"}], llm_id=1, prompt_id=1,
        full_prompt="x" * 180, current_message="y" * 60, tools=[{"name": "a"}], output_tokens=50)
    assert result == []


@pytest.mark.asyncio
@pytest.mark.parametrize("machine", ["GPT", "Claude", "Gemini", "OpenRouter"])
async def test_tool_continuation_fits_without_losing_current_turn_or_provider_roundtrip(monkeypatch, machine):
    from ai_runtime.tooling import context_budget as budget
    monkeypatch.setattr(budget, "model_input_token_limit", AsyncMock(return_value=3200))
    prefix = [{"role": "user", "content": "Old turn " + "words " * 700} for _ in range(15)]
    prefix.append({"role": "user", "content": "Current question: report progress."})
    call = {"name": "app_http_lookup", "arguments": {"q": "progress"}, "id": "call_progress"}
    if machine == "GPT":
        call["response_output_items"] = [
            {"type": "reasoning", "id": "opaque", "encrypted_content": "SIGNED_OPAQUE_VALUE", "summary": []},
            {"type": "function_call", "call_id": "call_progress", "name": "app_http_lookup", "arguments": '{"q":"progress"}'}]
    elif machine == "Claude":
        call["claude_content_blocks"] = [
            {"type": "thinking", "thinking": "opaque thought", "signature": "SIGNED_CLAUDE_VALUE"},
            {"type": "tool_use", "id": "call_progress", "name": "app_http_lookup", "input": {"q": "progress"}}]
    elif machine == "Gemini":
        from google.genai import types
        native = types.Content(role="model", parts=[
            types.Part.from_function_call(name=call["name"], args={"q": "progress"})])
        native.parts[0].thought_signature = b"SIGNED_GEMINI_VALUE"
        call["gemini_content"] = native
    elif machine == "OpenRouter":
        call["reasoning_content"] = "opaque thought"
        call["reasoning_details"] = [{"type": "reasoning.encrypted", "data": "SIGNED_COMPAT_VALUE"}]
    original_prefix, original_call = deepcopy(prefix), deepcopy(call)
    prepared = await budget.prepare_application_tool_budget(prefix, call, machine=machine,
        full_prompt="The original assistant prompt.", llm_id=1, max_tokens=300)
    messages = prepared.result_messages("A synthetic record. " * 5000)
    assert budget._tokens(messages) <= prepared.message_budget
    assert "Current question" in str(messages) and "app_http_lookup" in str(messages)
    assert "truncated by Aurvek" in str(messages)
    assert len(prepared.prefix) < len(prefix)
    assert prepared.prefix[-1] is prefix[-1]
    assert prefix == original_prefix and call == original_call
    if machine == "GPT":
        assert messages[-3] is call["response_output_items"][0]
        assert messages[-2] is call["response_output_items"][1]
    elif machine == "Claude":
        assert messages[-2]["content"] is call["claude_content_blocks"]
    elif machine == "Gemini":
        assert messages[-2] is call["gemini_content"]
    elif machine == "OpenRouter":
        assert messages[-2]["reasoning_content"] == call["reasoning_content"]
        assert messages[-2]["reasoning_details"] is call["reasoning_details"]


@pytest.mark.asyncio
@pytest.mark.parametrize("drop,margin", [(0, 0), (2, 0), (2, -1), (5, 0)])
async def test_tool_history_retains_maximal_fitting_suffix(monkeypatch, drop, margin):
    from ai_runtime.tooling import context_budget as budget

    prefix = [{"role": "user", "content": f"Turn {i}: " + "history " * 30} for i in range(6)]
    original = deepcopy(prefix)
    call = {"name": "app_http_lookup", "arguments": {}, "id": "lookup"}
    probe = "x " * 512
    message_budget = budget._tokens(budget.ApplicationToolBudget(prefix[drop:], call, "GPT", 0)._messages(probe)) + margin
    monkeypatch.setattr(budget, "model_input_token_limit", AsyncMock(return_value=message_budget + 256))

    prepared = await budget.prepare_application_tool_budget(prefix, call, machine="GPT", full_prompt="", llm_id=1)

    expected_drop = drop + (1 if margin < 0 else 0)
    assert prepared.message_budget == message_budget
    assert prepared.prefix == prefix[expected_drop:]
    assert prepared.prefix is not prefix
    assert all(retained is source for retained, source in zip(prepared.prefix, prefix[expected_drop:]))
    assert prefix == original
    assert budget._tokens(prepared._messages(probe)) <= message_budget
    if expected_drop:
        previous = budget.ApplicationToolBudget(prefix[expected_drop - 1:], call, "GPT", message_budget)
        assert budget._tokens(previous._messages(probe)) > message_budget


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1])
@pytest.mark.parametrize("margin", [0, -1])
async def test_tool_history_empty_or_current_only_at_budget_boundary(monkeypatch, count, margin):
    from ai_runtime.tooling import context_budget as budget
    from integrations.embed.models import EmbedError

    prefix = [{"role": "user", "content": "Current question"}] * count
    call = {"name": "app_http_lookup", "arguments": {}, "id": "lookup"}
    message_budget = budget._tokens(budget.ApplicationToolBudget(prefix, call, "GPT", 0)._messages("x " * 512)) + margin
    monkeypatch.setattr(budget, "model_input_token_limit", AsyncMock(return_value=message_budget + 256))
    if margin < 0:
        with pytest.raises(EmbedError, match="tool_context_too_large"):
            await budget.prepare_application_tool_budget(prefix, call, machine="GPT", full_prompt="", llm_id=1)
    else:
        prepared = await budget.prepare_application_tool_budget(prefix, call, machine="GPT", full_prompt="", llm_id=1)
        assert prepared.prefix == prefix
    assert len(prefix) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("machine", ["GPT", "Claude", "Gemini", "OpenRouter"])
@pytest.mark.parametrize("shortfall", [0, 1])
async def test_locked_history_counts_tool_schemas_for_every_provider(monkeypatch, machine, shortfall):
    from ai_runtime.tooling import context_budget as budget
    from integrations.embed.models import EmbedError

    prefix = [{"role": "user", "content": text} for text in ("Old history " * 30, "Current question")]
    original = deepcopy(prefix)
    call = {"name": "app_http_lookup", "arguments": {}, "id": "lookup"}
    tools = [{"name": call["name"], "description": "Read permitted information " * 30}]
    required = budget._tokens(budget.ApplicationToolBudget(prefix, call, machine, 0)._messages("x " * 512))
    limit = required + budget._tokens(tools) + budget.estimate_message_tokens("Prompt") + 128 + 256
    monkeypatch.setattr(history, "get_llm_info", AsyncMock(return_value={
        "context_window_tokens": limit - shortfall,
    }))
    kwargs = dict(machine=machine, full_prompt="Prompt", llm_id=1, max_tokens=128, provider_tools=tools)

    if shortfall:
        with pytest.raises(EmbedError, match="tool_context_too_large"):
            await budget.prepare_application_tool_budget(prefix, call, allow_history_trim=False, **kwargs)
        prepared = await budget.prepare_application_tool_budget(prefix, call, **kwargs)
        assert prepared.prefix == prefix[1:]
    else:
        prepared = await budget.prepare_application_tool_budget(prefix, call, allow_history_trim=False, **kwargs)
        assert prepared.prefix == prefix
    assert prepared.message_budget == required - shortfall
    assert prepared.prefix[-1] is prefix[-1]
    assert prefix == original


@pytest.mark.asyncio
async def test_too_large_current_input_rejects_before_remote_effect_can_begin(monkeypatch):
    from ai_runtime.tooling import context_budget as budget
    from integrations.embed.models import EmbedError
    monkeypatch.setattr(budget, "model_input_token_limit", AsyncMock(return_value=1000))
    with pytest.raises(EmbedError, match="tool_context_too_large"):
        await budget.prepare_application_tool_budget([{"role": "user", "content": "x " * 6000}],
            {"name": "app_http_write", "arguments": {}, "id": "write"},
            machine="GPT", full_prompt="prompt", llm_id=1, max_tokens=100)


@pytest.mark.asyncio
async def test_media_error_continuation_uses_its_prepared_application_context(monkeypatch):
    from types import SimpleNamespace
    from ai_runtime.tooling import context_budget as budget, execution

    monkeypatch.setattr(budget, "model_input_token_limit", AsyncMock(return_value=2000))
    messages = [{"role": "user", "content": "old history " * 500} for _ in range(8)]
    messages.append({"role": "user", "content": "Draw a red square."})
    call = {"name": "synthetic_media_error", "arguments": {}, "id": "media_error"}
    prepared = await budget.prepare_application_tool_budget(messages, call,
        machine="Claude", full_prompt="Prompt", llm_id=1, max_tokens=300)
    expected = prepared.result_messages("Error: No image data returned from Gemini model")

    async def handler(*args):
        yield 'data: {"content":"No image data returned from Gemini model","is_error":true}\n\n'

    async def response(**kwargs):
        assert kwargs["messages"] == expected
        assert budget._tokens(kwargs["messages"]) <= prepared.message_budget
        assert kwargs["billing_reservation_id"] == "source-ai-hold"
        yield 'data: {"content":"No se pudo crear la imagen."}\n\n'

    monkeypatch.setitem(execution.function_handlers, call["name"], handler)
    monkeypatch.setattr(execution, "call_claude_api", response)
    monkeypatch.setattr(execution, "revalidate_user_billing", AsyncMock(return_value=True))
    extend = AsyncMock()
    monkeypatch.setattr(execution, "extend_ai_reservation", extend)
    chunks = [chunk async for chunk in execution.handle_function_call(
        call["name"], {}, messages, "test-model", 0.3, 300, "", 1,
        SimpleNamespace(id=1), None, 10, 4, 14, None, 1, "Claude", "Prompt",
        billing_reservation_id="source-ai-hold", billing_followup_hold_amount=0.04,
        application_tool_budget=prepared, tool_call=call)]
    assert chunks == ['data: {"content":"No se pudo crear la imagen."}\n\n']
    extend.assert_awaited_once()
