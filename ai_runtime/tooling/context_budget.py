"""Bound a tool roundtrip while retaining provider-native items."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ai_runtime.context.history import model_input_token_limit
from ai_runtime.dependencies import estimate_message_tokens
from integrations.embed.models import EmbedError
from memory.config import resolve_no_memory_context_max_tokens


def _serializable(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, dict):
        return {str(key): _serializable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serializable(item) for item in value]
    return value


def _tokens(value):
    import orjson
    return estimate_message_tokens(orjson.dumps(_serializable(value), default=str).decode())


@dataclass
class ApplicationToolBudget:
    prefix: list
    tool_call: dict | list[dict]
    machine: str
    message_budget: int
    turn_metadata: dict | None = None

    def _calls(self) -> list[dict]:
        return list(self.tool_call) if isinstance(self.tool_call, list) else [self.tool_call]

    def _messages(self, result):
        from .execution import _build_tool_batch_response_messages
        calls = self._calls()
        results = list(result) if isinstance(result, list) else [result] * len(calls)
        messages = list(self.prefix)
        _build_tool_batch_response_messages(
            messages, calls, results, self.machine, turn_metadata=self.turn_metadata
        )
        return messages

    def maximum_input_tokens(self, full_prompt, provider_tools=None):
        """Price the known tool call(s) plus the already bounded result text."""
        from billing.usage_reservations import estimate_structured_billing_tokens
        from .execution import TOOL_RESULT_MAX_BYTES

        calls = self._calls()
        return estimate_structured_billing_tokens(
            full_prompt, _serializable(self._messages([""] * len(calls))),
            _serializable(provider_tools),
        ) + len(calls) * TOOL_RESULT_MAX_BYTES + 2048

    def result_messages(self, result: Any):
        from .execution import truncate_tool_result_for_ai
        calls = self._calls()
        if isinstance(result, list):
            texts = [truncate_tool_result_for_ai(item) for item in result]
        else:
            texts = [truncate_tool_result_for_ai(result)]
        if len(texts) != len(calls):
            raise ValueError("Tool result count does not match tool call count")
        candidate = self._messages(texts)
        if _tokens(candidate) <= self.message_budget:
            return candidate
        # Cut only the untrusted tool result(s); signed reasoning, current input
        # and the tool-call/result pair(s) retain their complete native structure.
        suffix = "\n[Tool result truncated by Aurvek to fit this model. Do not infer omitted data.]"
        if len(texts) == 1:
            text = texts[0]
            low, high = 0, len(text)
            best = self._messages([suffix])
            if _tokens(best) > self.message_budget:
                raise EmbedError("tool_context_too_large", 413)
            while low <= high:
                middle = (low + high) // 2
                candidate = self._messages([text[:middle] + suffix])
                if _tokens(candidate) <= self.message_budget:
                    best, low = candidate, middle + 1
                else:
                    high = middle - 1
            return best

        def _capped(limit: int) -> list[str]:
            return [
                (item[:limit] + suffix) if len(item) > limit else item
                for item in texts
            ]

        best = self._messages(_capped(0))
        if _tokens(best) > self.message_budget:
            raise EmbedError("tool_context_too_large", 413)
        low, high = 0, max((len(item) for item in texts), default=0)
        while low <= high:
            middle = (low + high) // 2
            candidate = self._messages(_capped(middle))
            if _tokens(candidate) <= self.message_budget:
                best, low = candidate, middle + 1
            else:
                high = middle - 1
        return best


async def prepare_application_tool_budget(messages, tool_call, *, machine, full_prompt,
                                           llm_id, prompt_id=None, max_tokens=0, provider_tools=None,
                                           allow_history_trim=True, turn_metadata: dict | None = None):
    """Validate room before any effect; trim old history, never the current turn."""
    limit = await model_input_token_limit(llm_id, output_tokens=max_tokens)
    if limit is None:
        # Unknown model limits use the operator's conservative context setting.
        limit, _ = await resolve_no_memory_context_max_tokens(llm_id=llm_id, prompt_id=prompt_id)
        limit -= max(0, int(max_tokens))
    budget = limit - estimate_message_tokens(full_prompt or "") - 256
    if provider_tools:
        budget -= _tokens(provider_tools)  # Tool schemas count against every provider context.
    prepared = ApplicationToolBudget(list(messages), tool_call, machine, budget, turn_metadata=turn_metadata)
    calls = prepared._calls()
    # Keep useful result room in addition to the complete opaque tool roundtrip.
    probe = "x " * 512 if len(calls) == 1 else ["x " * 256] * len(calls)
    if _tokens(prepared._messages(probe)) <= budget:
        return prepared
    original_prefix = prepared.prefix
    if not allow_history_trim or len(original_prefix) <= 1:
        raise EmbedError("tool_context_too_large", 413)
    # The tool roundtrip is independent of the prefix, and the estimator is
    # monotone in serialized length. Find the smallest old-history removal.
    low, high = 1, len(original_prefix) - 1
    while low < high:
        middle = (low + high) // 2
        prepared.prefix = original_prefix[middle:]
        if _tokens(prepared._messages(probe)) <= budget:
            high = middle
        else:
            low = middle + 1
    prepared.prefix = original_prefix[low:]
    if _tokens(prepared._messages(probe)) > budget:
        raise EmbedError("tool_context_too_large", 413)
    return prepared
