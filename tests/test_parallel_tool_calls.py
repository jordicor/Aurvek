"""Parallel tool calls: provider batching, hard caps, concurrency, and budget visibility."""
import asyncio
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import orjson
import pytest
import pytest_asyncio

from ai_runtime import messages
from ai_runtime.persistence import messages as persistence
from ai_runtime.providers import claude, gemini, openai_chat, openai_responses, xai
from ai_runtime.tooling import context_budget, execution
from integrations.applications import tool_handoff, tools as app_tools
from tests.gemini_fixtures import chunk as gemini_chunk, setup_gemini
from tests.tool_call_fixtures import SCHEMA, SyntheticUser, configuration
from tests.test_claude_inference_parameters import _FakeSession as ClaudeSession
from tests.test_native_live_integration import scripted_search
from tests.test_openai_chat_reasoning import _FakeSession as ChatSession
from tests.test_xai_responses import _FakeSession as ResponsesSession


# ---------------------------------------------------------------------------
# 1. Pure ToolLoop batching, hard caps, deduplication, and budget helpers
# ---------------------------------------------------------------------------


def test_tool_loop_plan_batch_enforces_hard_cap_and_deduplication():
    loop = execution.ToolLoop(max_rounds=5)
    calls = [
        {"id": f"c{i}", "name": "query_perplexity", "arguments": {"query": f"watch {i}"}}
        for i in range(1, 8)
    ]
    # Insert an in-turn duplicate of watch 1 at index 1
    calls.insert(1, {"id": "c_dup", "name": "query_perplexity", "arguments": {"query": "watch 1"}})

    planned = loop.plan_batch(calls, "Checking watches.", per_turn_limit=5)
    assert len(planned) == 8
    # Index 0 runs; index 1 is duplicate (does not consume budget); indices 2..5 run (total 5); indices 6..7 blocked
    executed = [idx for idx, (_, synth) in enumerate(planned) if synth is None]
    assert executed == [0, 2, 3, 4, 5]
    assert loop.rounds == 5
    assert loop.remaining() == 0
    assert not loop.offers_tools()
    assert orjson.loads(planned[1][1])["error_code"] == "duplicate_tool_call_in_turn"
    assert orjson.loads(planned[6][1])["error_code"] == "tool_call_limit_exceeded"
    assert orjson.loads(planned[7][1])["error_code"] == "tool_call_limit_exceeded"


def test_tool_loop_plan_batch_enforces_cumulative_and_per_tool_caps():
    loop = execution.ToolLoop(max_rounds=5)
    tool_caps = {
        "query_perplexity": 5,
        "search_scratchpad_history": 3,
    }
    turn1 = [
        {"id": f"s{i}", "name": "search_scratchpad_history", "arguments": {"query": f"topic {i}"}}
        for i in range(4)
    ]
    p1 = loop.plan_batch(turn1, "", tool_caps=tool_caps)
    assert [i for i, (_, s) in enumerate(p1) if s is None] == [0, 1, 2]
    assert orjson.loads(p1[3][1])["error_code"] == "tool_call_limit_exceeded"
    assert loop.rounds == 3
    assert loop.remaining() == 2

    # Turn 2 asks for 3 web searches -> only 2 may run (total 5), 3rd blocked.
    turn2 = [
        {"id": f"w{i}", "name": "query_perplexity", "arguments": {"query": f"web {i}"}}
        for i in range(3)
    ]
    p2 = loop.plan_batch(turn2, "", tool_caps=tool_caps)
    assert [i for i, (_, s) in enumerate(p2) if s is None] == [0, 1]
    assert orjson.loads(p2[2][1])["error_code"] == "tool_call_limit_exceeded"
    assert loop.rounds == 5
    assert loop.remaining() == 0
    assert not loop.offers_tools()


def test_tool_loop_blocks_cross_turn_readonly_repeats_and_prevents_spin():
    loop = execution.ToolLoop(max_rounds=5)
    p1 = loop.plan_batch([
        {"id": "c1", "name": "query_perplexity", "arguments": {"query": "watch A"}},
        {"id": "c2", "name": "query_perplexity", "arguments": {"query": "watch B"}},
    ], "")
    assert [s for _, s in p1] == [None, None]
    assert loop.rounds == 2

    # Repeating only watch A in turn 2 must not execute again and must finalize the loop
    p2 = loop.plan_batch([
        {"id": "c3", "name": "query_perplexity", "arguments": {"query": "watch A"}},
    ], "")
    assert orjson.loads(p2[0][1])["error_code"] == "repeated_tool_call"
    assert loop.rounds == 2
    assert loop.final is True
    assert not loop.offers_tools()


def test_budget_notice_and_system_prompt_guidance():
    # JSON result gets structured _tool_budget field without breaking JSON parsing
    annotated_json = execution.attach_tool_budget_notice(
        '{"ok":true,"threads":[]}', used=2, max_calls=5, remaining=3,
    )
    parsed = orjson.loads(annotated_json)
    assert parsed["ok"] is True
    assert parsed["_tool_budget"] == {"used": 2, "max": 5, "remaining": 3}

    # Plain text result gets readable remaining footer
    annotated_text = execution.attach_tool_budget_notice(
        "Watch specs.", used=5, max_calls=5, remaining=0,
    )
    assert "Watch specs." in annotated_text
    assert "5/5 used, 0 remaining" in annotated_text

    # System prompt guidance lists active caps cleanly
    guidance = execution.build_tool_call_budget_guidance(
        {"query_perplexity", "search_scratchpad_history", "lookup_platform_help", "generateImage"},
    )
    assert "TOOL CALL LIMITS:" in guidance
    assert "up to 5 calls per turn" in guidance
    assert "`query_perplexity`" in guidance
    assert "`search_scratchpad_history`" in guidance
    assert "`lookup_platform_help`" in guidance
    assert "remaining" in guidance

    single_app_guidance = execution.build_tool_call_budget_guidance(
        {"app_http_lookup"}, application_scoped=True, app_max_tool_rounds=1,
    )
    assert "at most 1 tool call" in single_app_guidance


# ---------------------------------------------------------------------------
# 2. Provider adapters: parallel batch collection & continuation formatting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_adapter_collects_parallel_calls_with_signatures_and_formats_single_user_turn(monkeypatch):
    part = gemini.genai_types.Part
    module, _ = setup_gemini(monkeypatch, [
        gemini_chunk([part(text="Searching both watches.")]),
        gemini_chunk([
            part(function_call={"id": "fc_1", "name": "query_perplexity", "args": {"query": "Movado 0608012"}},
                 thought_signature=b"sig-1"),
            part(function_call={"id": "fc_2", "name": "query_perplexity", "args": {"query": "Movado 0607432"}},
                 thought_signature=b"sig-2"),
        ], finish="STOP"),
        gemini_chunk(usage={"promptTokenCount": 50, "candidatesTokenCount": 25, "totalTokenCount": 75}),
    ])
    events = [
        orjson.loads(event[6:])
        async for event in module.call_gemini_api(
            messages="watches", model="gemini-3.8-flash", temperature=0.3, max_tokens=200,
            prompt="sys", conversation_id=987664, current_user=SimpleNamespace(id=1),
            request=None, tools=[{"name": "query_perplexity"}], allow_parallel_tool_calls=True,
        )
        if event.startswith("data: {")
    ]
    batch_event = next(e for e in events if "tool_calls" in e)
    calls, meta, pre = execution.extract_tool_batch_from_event(batch_event)
    assert len(calls) == 2
    assert [c["arguments"]["query"] for c in calls] == ["Movado 0608012", "Movado 0607432"]
    assert pre == "Searching both watches."
    assert meta["_billing_usage"] == {"input_tokens": 50, "output_tokens": 25}

    continuation = []
    execution._build_tool_batch_response_messages(
        continuation, calls, ["Result A", "Result B"], "Gemini", turn_metadata=meta,
    )
    # One model Content (preserving signatures) + ONE user Content with 2 function_response parts
    assert len(continuation) == 2
    assert continuation[0].role == "model"
    assert [p.thought_signature for p in continuation[0].parts if p.function_call] == [b"sig-1", b"sig-2"]
    assert continuation[1].role == "user"
    assert len(continuation[1].parts) == 2
    assert [p.function_response.id for p in continuation[1].parts] == ["fc_1", "fc_2"]
    assert [p.function_response.response["result"] for p in continuation[1].parts] == ["Result A", "Result B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "xai", "chat", "claude"])
async def test_other_providers_collect_parallel_calls_when_enabled_and_build_valid_continuation(monkeypatch, provider):
    providers = {
        "openai": (openai_responses, openai_responses.call_gpt_responses_api, "GPT", ResponsesSession),
        "xai": (xai, xai.call_xai_responses_api, "xAI", ResponsesSession),
        "chat": (openai_chat, openai_chat.call_llm_api, "OpenRouter", ChatSession),
        "claude": (claude, claude.call_claude_api, "Claude", ClaudeSession),
    }
    module, call, machine, base_session = providers[provider]
    captured = {}

    if provider == "claude":
        payload = [b"data: " + orjson.dumps(ev) + b"\n" for ev in [
            {"type": "message_start", "message": {"usage": {"input_tokens": 20}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "tool_use", "id": "toolu_1", "name": "query_perplexity", "input": {}}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"query":"watch 1"}'}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "tool_use", "id": "toolu_2", "name": "query_perplexity", "input": {}}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta", "partial_json": '{"query":"watch 2"}'}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 12}},
            {"type": "message_stop"},
        ]]
        session = base_session(captured, stream_lines=payload)
    elif provider == "chat":
        events_raw = [
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "function": {"name": "query_perplexity", "arguments": '{"query":'}},
            ]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 1, "id": "call_2", "function": {"name": "query_perplexity", "arguments": '{"query":"watch 2"}'}},
            ]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": '"watch 1"}'}},
            ]}}], "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32}},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
        payload = "\n\n".join("data: " + orjson.dumps(e).decode() for e in events_raw) + "\n\ndata: [DONE]\n\n"
        session = base_session(payload, captured)
    else:
        fc1 = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "query_perplexity", "arguments": '{"query":"watch 1"}'}
        fc2 = {"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "query_perplexity", "arguments": '{"query":"watch 2"}'}
        events_raw = [
            {"type": "response.output_item.added", "output_index": 0, "item": {**fc1, "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1", "delta": '{"query":'},
            {"type": "response.output_item.added", "output_index": 1, "item": {**fc2, "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_2", "delta": fc2["arguments"]},
            {"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1", "delta": '"watch 1"}'},
            {"type": "response.completed", "response": {
                "status": "completed",
                "usage": {"input_tokens": 20, "output_tokens": 12},
                "output": [fc1, fc2],
            }},
        ]
        payload = "\n\n".join("data: " + orjson.dumps(e).decode() for e in events_raw) + "\n\n"
        session = base_session(payload, captured)

    monkeypatch.setattr(module.aiohttp, "ClientSession", lambda *args, **kwargs: session)
    monkeypatch.setitem(module.stop_signals, 456, False)
    monkeypatch.setattr(module, "record_provider_success_for_label", AsyncMock())
    monkeypatch.setattr(module, "record_provider_error_for_label", AsyncMock())
    monkeypatch.setattr(module, "accumulate_ai_provider_call_usage", AsyncMock(return_value=(20, 12)))

    kwargs = dict(
        messages=[{"role": "user", "content": "Compare two watches."}],
        model="test-model", temperature=0.3, max_tokens=200, prompt="Assistant",
        conversation_id=456, current_user=SimpleNamespace(id=1), request=None,
        billing_reservation_id="hold-1", allow_parallel_tool_calls=True,
    )
    if provider == "chat":
        kwargs.update(api_url="https://example.invalid", api_key="fixture", provider_label="OpenRouter",
                      tools=[{"type": "function", "function": {"name": "query_perplexity"}}])
    elif provider == "claude":
        kwargs.update(user_api_key="fixture",
                      tools=[{"name": "query_perplexity", "input_schema": {"type": "object"}}])
    else:
        kwargs.update(user_api_key="fixture", tools=[{"type": "function", "name": "query_perplexity"}])

    events = [orjson.loads(c[6:]) async for c in call(**kwargs) if c.startswith("data: {")]
    batch = next(e for e in events if "tool_calls" in e)
    calls, meta, _ = execution.extract_tool_batch_from_event(batch)
    assert [c["arguments"] for c in calls] == [{"query": "watch 1"}, {"query": "watch 2"}]

    if provider in {"openai", "xai"}:
        assert captured["json"]["parallel_tool_calls"] is True
    elif provider == "claude":
        assert "disable_parallel_tool_use" not in captured["json"]["tool_choice"]

    continuation = []
    execution._build_tool_batch_response_messages(
        continuation, calls, ["Spec 1", "Spec 2"], machine, turn_metadata=meta,
    )
    if provider in {"openai", "xai"}:
        assert [m["type"] for m in continuation] == ["function_call", "function_call", "function_call_output", "function_call_output"]
        assert [m["call_id"] for m in continuation[-2:]] == ["call_1", "call_2"]
    elif provider == "claude":
        assert len(continuation) == 2
        assert len(continuation[0]["content"]) == 2
        assert len(continuation[1]["content"]) == 2
        assert [b["tool_use_id"] for b in continuation[1]["content"]] == ["toolu_1", "toolu_2"]
    else:
        assert len(continuation) == 3
        assert len(continuation[0]["tool_calls"]) == 2
        assert [m["tool_call_id"] for m in continuation[1:]] == ["call_1", "call_2"]


# ---------------------------------------------------------------------------
# 3. End-to-end get_ai_response + real Gemini adapter tests
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def gemini_chat(tmp_path, monkeypatch):
    """Real get_ai_response + real call_gemini_api with scripted multi-call turns."""
    import common
    from tools import perplexity

    path = tmp_path / "parallel_chat.sqlite"
    async with aiosqlite.connect(path) as db:
        await db.executescript(SCHEMA)
        await db.execute("INSERT INTO CONVERSATIONS(id,user_id,role_id) VALUES (1,1,10)")
        await db.execute("UPDATE PROMPTS SET disable_web_search=0")
        await db.execute("UPDATE USER_DETAILS SET web_search_enabled=1,web_search_mode='perplexity'")
        await db.commit()

    @asynccontextmanager
    async def connect(readonly=False):
        async with aiosqlite.connect(path) as db:
            db.row_factory = aiosqlite.Row
            yield db

    env = SimpleNamespace(
        turns=[],
        requests=[],
        path=path,
        connect=connect,
        search_barrier_count=0,
        search_max_concurrent=0,
        fail_queries=set(),
    )
    prompt = "You are Aurvek."
    monkeypatch.setattr(messages, "get_db_connection", connect)
    monkeypatch.setattr(messages, "ensure_conversation_privacy_schema", AsyncMock())
    monkeypatch.setattr(messages, "build_assistant_prompt_context", AsyncMock(return_value={
        "prompt_base": prompt, "has_extensions": False, "internal_turn_context": None}))
    monkeypatch.setattr(messages, "get_effective_blocks", AsyncMock(return_value=[]))
    monkeypatch.setattr(messages, "assemble_system_prompt", lambda blocks, variables, base, *args: base)
    monkeypatch.setattr(messages, "_resolve_memory_context", AsyncMock(return_value=SimpleNamespace(
        provider="none", active=False, reason="disabled", full_prompt=prompt)))
    monkeypatch.setattr(messages, "_context_messages_for_memory_provider", lambda items, decision: items)
    monkeypatch.setattr(messages, "prepare_trusted_input_context",
                        AsyncMock(side_effect=lambda full, items, **kwargs: (full, items)))
    monkeypatch.setattr(messages, "get_user_memory_health_snapshot", lambda *args, **kwargs: None)
    monkeypatch.setattr(messages, "should_surface_memory_health", lambda health: False)
    monkeypatch.setattr(messages, "apply_no_memory_context_budget",
                        AsyncMock(side_effect=lambda items, **kwargs: items))
    monkeypatch.setattr(common, "get_user_api_key_mode", AsyncMock(return_value="system_only"))
    monkeypatch.setattr(common, "resolve_api_key_for_provider", lambda *args: (None, True))
    monkeypatch.setattr(app_tools, "application_tool_catalog",
                        AsyncMock(side_effect=lambda user, conversation, tools: (None, tools)))
    monkeypatch.setattr("integrations.embed.runtime.is_embed_conversation", AsyncMock(return_value=False))
    monkeypatch.setattr(tool_handoff, "complete_tool_handoff", AsyncMock(return_value=None))
    monkeypatch.setattr(messages, "get_variable_billing_rates", AsyncMock(return_value=SimpleNamespace(
        input_per_token=.000001, output_per_token=.000004)))
    monkeypatch.setattr(messages, "get_user_billing_availability", AsyncMock(return_value={"available": 100}))
    monkeypatch.setattr(messages, "revalidate_user_billing", AsyncMock(return_value=True))
    monkeypatch.setattr(messages, "reserve_ai_usage", AsyncMock(return_value="model-hold"))
    env.holds, env.settle = AsyncMock(), AsyncMock()
    monkeypatch.setattr(messages, "extend_ai_reservation", env.holds)
    monkeypatch.setattr(messages, "_settle_or_refund_ai_reservation", env.settle)
    monkeypatch.setattr(context_budget, "model_input_token_limit", AsyncMock(return_value=32768))
    monkeypatch.setattr(persistence, "get_db_connection", connect)
    monkeypatch.setattr(persistence, "record_chat_turn", AsyncMock())
    monkeypatch.setattr("chat.services.privacy.is_incognito_conversation", AsyncMock(return_value=False))
    monkeypatch.setitem(messages.stop_signals, 1, False)

    env.search = scripted_search(env, monkeypatch)
    active_searches = 0
    barrier_arrived = 0
    barrier_ready = asyncio.Event()

    async def tracked_search(query):
        nonlocal active_searches, barrier_arrived
        active_searches += 1
        env.search_max_concurrent = max(env.search_max_concurrent, active_searches)
        try:
            if env.search_barrier_count > 1:
                barrier_arrived += 1
                if barrier_arrived >= env.search_barrier_count:
                    barrier_ready.set()
                await asyncio.wait_for(barrier_ready.wait(), timeout=2.0)
            if query in env.fail_queries:
                raise RuntimeError(f"Synthetic Perplexity error for {query}")
            return perplexity._parse_perplexity_response(
                {
                    "choices": [{"message": {"content": f"Research for: {query}"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 12},
                },
                perplexity._research_payload(query),
            )
        finally:
            active_searches -= 1

    env.search.side_effect = tracked_search
    env.search_settle = perplexity.settle_ai_reservation_components
    env.usage = AsyncMock(side_effect=lambda **kw: (kw["reported_input_tokens"], kw["reported_output_tokens"]))
    monkeypatch.setattr(gemini, "accumulate_ai_provider_call_usage", env.usage)
    monkeypatch.setattr(gemini, "record_provider_success_for_label", AsyncMock())
    monkeypatch.setattr(gemini, "record_provider_error_for_label", AsyncMock())

    async def save(*args, **kwargs):
        return await persistence.save_content_to_db(*args, **kwargs, persistence_only=True)

    monkeypatch.setattr(gemini, "save_content_to_db", save)

    class Models:
        async def generate_content_stream(self, **kwargs):
            env.requests.append(copy.deepcopy(kwargs))
            turn = len(env.requests)
            config = kwargs["config"]
            final_mode = bool(config.tool_config and config.tool_config.function_calling_config.mode == "NONE")
            scripted = env.turns.pop(0) if (env.turns and not final_mode) else None

            async def stream():
                if scripted is None:
                    parts = [gemini.genai_types.Part(text="Ambos Movado son muy buena eleccion.")]
                else:
                    parts = [
                        gemini.genai_types.Part(
                            function_call={"name": name, "args": args, "id": f"fc-{turn}-{idx}"},
                            thought_signature=f"sig-{turn}-{idx}".encode(),
                        )
                        for idx, (name, args) in enumerate(scripted)
                    ]
                yield gemini_chunk(parts, finish="STOP", usage={
                    "promptTokenCount": 100 * turn, "candidatesTokenCount": 30, "totalTokenCount": 100 * turn + 30,
                })
            return stream()

    monkeypatch.setattr(gemini.google_genai, "Client", lambda **kwargs:
                        SimpleNamespace(aio=SimpleNamespace(models=Models(), aclose=AsyncMock())))

    async def run(turns, *, user_can_generate_images=False):
        env.turns = list(turns)
        user = SyntheticUser()
        user.can_generate_images = user_can_generate_images
        events = []
        async for event in messages.get_ai_response(
            "Movado 0608012 y Movado 0607432", [], 1, "Gemini", "gemini-3.8-flash",
            user, None, 400, user_message="Movado 0608012 y Movado 0607432", llm_id=7,
            input_token_cost_per_million=1, output_token_cost_per_million=4,
        ):
            if isinstance(event, str) and event.startswith("data: {"):
                events.append(json.loads(event[6:]))
        async with connect() as db:
            rows = await (await db.execute("SELECT type,message FROM MESSAGES ORDER BY id")).fetchall()
        return events, [tuple(row) for row in rows]

    env.run = run
    return env


@pytest.mark.asyncio
async def test_gemini_parallel_two_watches_runs_concurrently_and_reports_budget(gemini_chat):
    gemini_chat.search_barrier_count = 2
    events, rows = await gemini_chat.run([
        [
            ("query_perplexity", {"query": "Movado Moda Bangle Bicolor 0608012"}),
            ("query_perplexity", {"query": "Movado Modern 47 0607432"}),
        ],
    ])
    # Both Perplexity queries ran concurrently in one round
    assert gemini_chat.search_max_concurrent == 2
    assert gemini_chat.search.await_count == 2
    assert gemini_chat.search_settle.await_count == 2
    assert len(gemini_chat.requests) == 2

    # Turn 1 system instruction tells Gemini the tool limits
    sys_prompt = gemini_chat.requests[0]["config"].system_instruction
    assert "TOOL CALL LIMITS:" in sys_prompt
    assert "up to 5 calls per turn" in sys_prompt
    assert "`query_perplexity`" in sys_prompt

    # Turn 2 contains single model Content (with 2 calls + signatures) and single user Content (with 2 responses + budget)
    turn2_contents = gemini_chat.requests[1]["contents"]
    model_turn = turn2_contents[-2]
    user_turn = turn2_contents[-1]
    assert model_turn.role == "model"
    assert [p.thought_signature for p in model_turn.parts if p.function_call] == [b"sig-1-0", b"sig-1-1"]
    assert user_turn.role == "user"
    assert len(user_turn.parts) == 2
    assert "Research for: Movado Moda Bangle Bicolor 0608012" in user_turn.parts[0].function_response.response["result"]
    assert "Research for: Movado Modern 47 0607432" in user_turn.parts[1].function_response.response["result"]
    assert "[Tool call budget: 2/5 used, 3 remaining for this reply.]" in user_turn.parts[1].function_response.response["result"]

    # Frontend receives exactly one searching=True and one searching=False event
    assert [e["searching"] for e in events if "searching" in e] == [True, False]
    assert not any(e.get("error") for e in events)
    assert rows == [("user", "Movado 0608012 y Movado 0607432"), ("bot", "Ambos Movado son muy buena eleccion.")]


@pytest.mark.asyncio
async def test_gemini_excess_parallel_calls_never_exceed_hard_cap(gemini_chat):
    seven_calls = [
        ("query_perplexity", {"query": f"watch {i}"})
        for i in range(1, 8)
    ]
    events, rows = await gemini_chat.run([seven_calls])

    # Hard cap of 5 is strictly enforced: only 5 searches run & are billed
    assert gemini_chat.search.await_count == 5
    assert gemini_chat.search_settle.await_count == 5
    assert len(gemini_chat.requests) == 2

    # Turn 2 has all 7 matching function_responses (5 real + 2 tool_call_limit_exceeded) and tools disabled
    user_turn = gemini_chat.requests[1]["contents"][-1]
    assert len(user_turn.parts) == 7
    for idx in range(5):
        assert f"Research for: watch {idx + 1}" in user_turn.parts[idx].function_response.response["result"]
    for idx in (5, 6):
        payload = orjson.loads(user_turn.parts[idx].function_response.response["result"])
        assert payload["error_code"] == "tool_call_limit_exceeded"
    assert orjson.loads(user_turn.parts[6].function_response.response["result"])["_tool_budget"] == {
        "used": 5, "max": 5, "remaining": 0, "budget_exhausted": True,
    }
    assert gemini_chat.requests[1]["config"].tool_config.function_calling_config.mode == "NONE"
    assert not any(e.get("error") for e in events)
    assert rows[-1][0] == "bot"


@pytest.mark.asyncio
async def test_gemini_multi_turn_parallel_enforces_cumulative_cap(gemini_chat):
    events, rows = await gemini_chat.run([
        [("query_perplexity", {"query": f"round1-{i}"}) for i in range(3)],
        [("query_perplexity", {"query": f"round2-{i}"}) for i in range(4)],
    ])
    # 3 in turn 1 + only 2 of 4 in turn 2 = 5 total
    assert gemini_chat.search.await_count == 5
    assert len(gemini_chat.requests) == 3
    assert "[Tool call budget: 3/5 used, 2 remaining" in gemini_chat.requests[1]["contents"][-1].parts[-1].function_response.response["result"]
    turn3_user = gemini_chat.requests[2]["contents"][-1]
    assert len(turn3_user.parts) == 4
    assert orjson.loads(turn3_user.parts[2].function_response.response["result"])["error_code"] == "tool_call_limit_exceeded"
    assert orjson.loads(turn3_user.parts[3].function_response.response["result"])["error_code"] == "tool_call_limit_exceeded"
    assert gemini_chat.requests[2]["config"].tool_config.function_calling_config.mode == "NONE"
    assert not any(e.get("error") for e in events)
    assert rows[-1][0] == "bot"


@pytest.mark.asyncio
async def test_gemini_mixed_non_batchable_tool_executes_nothing(gemini_chat):
    events, rows = await gemini_chat.run(
        [[
            ("query_perplexity", {"query": "watch 1"}),
            ("generateImage", {"prompt": "a watch"}),
        ]],
        user_can_generate_images=True,
    )
    assert gemini_chat.search.await_count == 0
    assert any(e.get("error_code") == "multiple_tool_calls_unsupported" for e in events)
    assert rows == []


@pytest.mark.asyncio
async def test_gemini_partial_search_failure_keeps_succeeded_result(gemini_chat):
    gemini_chat.fail_queries.add("Movado 0607432")
    events, rows = await gemini_chat.run([[
        ("query_perplexity", {"query": "Movado 0608012"}),
        ("query_perplexity", {"query": "Movado 0607432"}),
    ]])
    assert gemini_chat.search.await_count == 2
    assert gemini_chat.search_settle.await_count == 1
    assert len(gemini_chat.requests) == 2
    turn2_user = gemini_chat.requests[1]["contents"][-1]
    assert "Research for: Movado 0608012" in turn2_user.parts[0].function_response.response["result"]
    failed_payload = orjson.loads(turn2_user.parts[1].function_response.response["result"])
    assert failed_payload["error_code"] == "web_search_failed"
    assert not any(e.get("error") for e in events)
    assert rows[-1][0] == "bot"


@pytest.mark.asyncio
async def test_application_tool_budget_fairly_truncates_parallel_batch(monkeypatch):
    monkeypatch.setattr(context_budget, "model_input_token_limit", AsyncMock(return_value=2400))
    prefix = [{"role": "user", "content": "Compare two watches."}]
    calls = [
        {"name": "query_perplexity", "arguments": {"query": "watch 1"}, "id": "fc_1"},
        {"name": "query_perplexity", "arguments": {"query": "watch 2"}, "id": "fc_2"},
    ]
    native = gemini.genai_types.Content(
        role="model",
        parts=[
            gemini.genai_types.Part(function_call={"id": "fc_1", "name": "query_perplexity", "args": {"query": "watch 1"}}, thought_signature=b"s1"),
            gemini.genai_types.Part(function_call={"id": "fc_2", "name": "query_perplexity", "args": {"query": "watch 2"}}, thought_signature=b"s2"),
        ],
    )
    prepared = await context_budget.prepare_application_tool_budget(
        prefix, calls, machine="Gemini", full_prompt="System prompt", llm_id=1, max_tokens=200,
        turn_metadata={"gemini_content": native},
    )
    out = prepared.result_messages(["Alpha details. " * 2000, "Beta details. " * 2000])
    assert context_budget._tokens(out) <= prepared.message_budget
    assert out[-2] is native
    assert len(out[-1].parts) == 2
    r0 = out[-1].parts[0].function_response.response["result"]
    r1 = out[-1].parts[1].function_response.response["result"]
    assert "Alpha details." in r0 and "truncated by Aurvek" in r0
    assert "Beta details." in r1 and "truncated by Aurvek" in r1


@pytest.mark.asyncio
async def test_gemini_parallel_platform_help_runs_within_cap(gemini_chat, monkeypatch):
    from tools import platform_help

    async with gemini_chat.connect() as db:
        await db.execute("ALTER TABLE USERS ADD COLUMN role_id INTEGER DEFAULT 2")
        await db.execute("CREATE TABLE USER_ROLES (id INTEGER PRIMARY KEY, role_name TEXT)")
        await db.execute("INSERT INTO USER_ROLES VALUES (1, 'admin'), (2, 'user')")
        await db.commit()

    called_queries = []

    async def fake_lookup(conn, query, category, user_role, **kwargs):
        called_queries.append(query)
        return f"Help article for {query}", 1, f"art-{len(called_queries)}"

    monkeypatch.setattr(platform_help, "lookup_platform_help", fake_lookup)
    monkeypatch.setattr(platform_help, "log_help_query", AsyncMock())

    # 4 lookup_platform_help calls in one turn -> hard-capped at MAX_HELP_LOOKUP_CALLS (3)
    events, rows = await gemini_chat.run([[
        ("lookup_platform_help", {"query": "scratchpad"}),
        ("lookup_platform_help", {"query": "watchdog"}),
        ("lookup_platform_help", {"query": "billing"}),
        ("lookup_platform_help", {"query": "voices"}),
    ]])
    # Lookups may finish in any order. The model must receive them in request order.
    expected = ["scratchpad", "watchdog", "billing"]
    assert sorted(called_queries) == sorted(expected)
    turn2_user = gemini_chat.requests[1]["contents"][-1]
    assert len(turn2_user.parts) == 4
    for part, query in zip(turn2_user.parts, expected):
        assert f"Help article for {query}" in part.function_response.response["result"]
    assert orjson.loads(turn2_user.parts[3].function_response.response["result"])["error_code"] == "tool_call_limit_exceeded"
    assert gemini_chat.requests[1]["config"].tool_config.function_calling_config.mode == "NONE"
    assert not any(e.get("error") for e in events)
    assert rows[-1][0] == "bot"


@pytest.mark.asyncio
async def test_scratchpad_parallel_history_and_web_search_mixed_batch(gemini_chat, monkeypatch):
    from chat.services import scratchpad as scratchpad_svc, scratchpad_search

    async with gemini_chat.connect() as db:
        await db.execute("ALTER TABLE CONVERSATIONS ADD COLUMN is_scratchpad INTEGER DEFAULT 0")
        await db.execute("ALTER TABLE PROMPTS ADD COLUMN name TEXT DEFAULT 'Aurvek'")
        await db.execute("ALTER TABLE MESSAGES ADD COLUMN thread_id INTEGER")
        await db.execute(
            "CREATE TABLE SCRATCHPAD_THREADS ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, title_preview TEXT, "
            "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "last_activity TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "extracted_to_conversation_id INTEGER DEFAULT NULL, "
            "extracted_at TIMESTAMP DEFAULT NULL, extracted_chat_name TEXT DEFAULT NULL, "
            "thread_number INTEGER DEFAULT NULL, prompt_id INTEGER DEFAULT NULL)"
        )
        await db.execute("UPDATE CONVERSATIONS SET is_scratchpad = 1 WHERE id = 1")
        await db.commit()

    monkeypatch.setattr(scratchpad_svc, "is_scratchpad_conversation", AsyncMock(return_value=True))
    sp_calls = []

    async def fake_sp_lookup(conn, **kwargs):
        sp_calls.append(kwargs.get("query"))
        return {"ok": True, "threads": [{"thread_id": 1, "title": "Watch gift ideas"}]}

    monkeypatch.setattr(scratchpad_search, "lookup_scratchpad_history", fake_sp_lookup)

    events, rows = await gemini_chat.run([[
        ("search_scratchpad_history", {"query": "relojes"}),
        ("query_perplexity", {"query": "Movado 0608012"}),
        ("query_perplexity", {"query": "Movado 0607432"}),
    ]])
    assert sp_calls == ["relojes"]
    assert gemini_chat.search.await_count == 2
    turn2_user = gemini_chat.requests[1]["contents"][-1]
    assert len(turn2_user.parts) == 3
    assert orjson.loads(turn2_user.parts[0].function_response.response["result"])["ok"] is True
    assert "[Tool call budget: 3/5 used, 2 remaining for this reply.]" in turn2_user.parts[2].function_response.response["result"]
    assert not any(e.get("error") for e in events)
    assert rows[-1][0] == "bot"


@pytest.mark.asyncio
async def test_application_write_only_tools_reject_parallel_while_read_only_tools_allow_it(monkeypatch):
    from integrations.applications.http_tools import ApplicationHTTPToolService
    from integrations.applications.models import AssistantConfig

    # Verify ToolLoop disables parallel hint when allow_parallel=False (write-only app assistants)
    write_loop = execution.ToolLoop(max_rounds=5, allow_parallel=False)
    for machine in ("GPT", "xAI", "Claude", "Gemini", "OpenRouter"):
        assert write_loop.allow_parallel_for_machine(machine) is False

    # Verify read-capable ToolLoop enables parallel when >1 remain, and hints single when 1 remains on API-enforced providers
    read_loop = execution.ToolLoop(max_rounds=5, allow_parallel=True)
    read_loop.rounds = 3  # 2 remaining
    assert read_loop.allow_parallel_for_machine("GPT") is True
    assert read_loop.allow_parallel_for_machine("Claude") is True
    assert read_loop.allow_parallel_for_machine("Gemini") is True
    read_loop.rounds = 4  # 1 remaining
    assert read_loop.allow_parallel_for_machine("GPT") is False
    assert read_loop.allow_parallel_for_machine("xAI") is False
    assert read_loop.allow_parallel_for_machine("Claude") is False
    assert read_loop.allow_parallel_for_machine("Gemini") is True
    assert read_loop.allow_parallel_for_machine("OpenRouter") is True
    read_loop.rounds = 5  # 0 remaining
    assert read_loop.allow_parallel_for_machine("Gemini") is False
    assert hasattr(ApplicationHTTPToolService, "parallel_safe_tool_names")
    assert AssistantConfig(assistant_id="a", display_name="A", prompt_id=1, max_tool_rounds=3).max_tool_rounds == 3
    assert configuration(name="app_http_read").effect == "read"

