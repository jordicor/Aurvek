"""Exercise the image adapters without importing the tools startup registry."""

import ast
import asyncio
import base64
import importlib.util
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import orjson


ROOT = Path(__file__).resolve().parents[1]
MODEL = "gemini-nano-banana-3"
SERVICE = "IMAGE-GEMINI-NANO-BANANA-3-1K"
PRICES = {'1K': 0.039, '2K': 0.0585, '4K': 0.131625, '8K': 0.394875}


def load_functions(relative, names, namespace):
    # tools/__init__.py imports every tool, including maintenance entrypoints.
    # Compile only the actual adapter functions, with synthetic dependencies.
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef)
    ) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), relative, "exec"), namespace)
    return namespace


@pytest.mark.parametrize("relative", [
    "tools/generate_images.py", "tools/generate_images_cli.py",
])
@pytest.mark.parametrize("model", [MODEL, "gemini-2.5-flash-image"])
@pytest.mark.parametrize("has_final_image", [True, False])
def test_gemini_returns_final_image_and_keeps_legacy_requests(
    relative, model, has_final_image,
):
    parts = [{"thought": True, "inlineData": {
        "data": base64.b64encode(b"intermediate").decode(),
    }}]
    if has_final_image:
        parts.append({"inlineData": {
            "mimeType": "image/png",
            "data": base64.b64encode(b"final image").decode(),
        }})
    response = AsyncMock()
    response.status = 200
    response.json.return_value = {"candidates": [{
        "content": {"parts": parts}, "finishReason": "STOP",
    }]}
    response.__aenter__.return_value = response
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.post = Mock(return_value=response)
    succeeded = AsyncMock()
    names = {"generate_image_gemini"}
    if relative == "tools/generate_images.py":
        names.add("_validate_image_resolution")
    namespace = load_functions(relative, names, {
        "aiohttp": SimpleNamespace(ClientSession=Mock(return_value=session)),
        "asyncio": asyncio,
        "base64": base64,
        "GEMINI_IMAGE_MODEL": model,
        "IMAGE_GENERATION_ENGINE": "nano-banana",
        "GEMINI_API_KEY": "synthetic-test-key",
        "IMAGE_GENERATION_TIMEOUT": 120,
        "_mark_active_image_provider_succeeded": succeeded,
    })
    generation = namespace["generate_image_gemini"]("A blue bird", "16:9")
    if has_final_image:
        assert asyncio.run(generation) == (b"final image", "A blue bird", "16:9")
        if relative == "tools/generate_images.py":
            succeeded.assert_awaited_once()
    else:
        with pytest.raises(Exception, match="No image data"):
            asyncio.run(generation)
        succeeded.assert_not_awaited()
    args, kwargs = session.post.call_args
    assert args[0].endswith(f"/models/{model}:generateContent")
    config = kwargs["json"]["generationConfig"]
    if relative == "tools/generate_images.py" and model == MODEL:
        assert config["imageConfig"] == {"imageSize": "1K", "aspectRatio": "16:9"}
    else:
        assert "imageConfig" not in config


def test_nano_banana_billing_service_is_seeded_without_overwriting_prices(tmp_path):
    namespace = load_functions("tools/generate_images.py", {"_image_billing_service_name"}, {
        "IMAGE_GENERATION_ENGINE": "nano-banana", "GEMINI_IMAGE_MODEL": MODEL,
        "re": re,
    })
    assert namespace["_image_billing_service_name"]("A blue bird 16:9") == SERVICE
    for resolution in PRICES:
        assert namespace["_image_billing_service_name"]("A blue bird", resolution) == f'IMAGE-GEMINI-NANO-BANANA-3-{resolution}'
    spec = importlib.util.spec_from_file_location(
        "media_migration", ROOT / "migration_media_generation_services.py",
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    database = tmp_path / "synthetic.db"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.executescript((ROOT / "aurvek_schema.sql").read_text(encoding="utf-8"))
        for resolution, price in PRICES.items():
            name = f'IMAGE-GEMINI-NANO-BANANA-3-{resolution}'
            assert conn.execute("SELECT cost_per_unit FROM SERVICES WHERE name=?", (name,)).fetchone() == (price,)
            conn.execute("DELETE FROM SERVICES WHERE name=?", (name,))
    assert migration.migrate(str(database)) == {"inserted": 4}
    with closing(sqlite3.connect(database)) as conn, conn:
        assert conn.execute("SELECT cost_per_unit FROM SERVICES WHERE name=?", (SERVICE,)).fetchone() == (0.039,)
        conn.execute("UPDATE SERVICES SET cost_per_unit=0.05 WHERE name=?", (SERVICE,))
    assert migration.migrate(str(database)) == {"inserted": 0}
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT cost_per_unit FROM SERVICES WHERE name=?", (SERVICE,)).fetchone() == (0.05,)


@pytest.mark.parametrize('resolution', ['1K', '2K', '4K', '8K'])
def test_resolution_reaches_google(resolution):
    response = AsyncMock()
    response.status = 200
    response.__aenter__.return_value = response
    response.json.return_value = {'candidates': [{'content': {'parts': [
        {'inlineData': {'data': base64.b64encode(b'final').decode()}},
    ]}}]}
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.post = Mock(return_value=response)
    namespace = load_functions('tools/generate_images.py', {
        'generate_image', 'generate_image_gemini', '_validate_image_resolution',
    }, {
        'aiohttp': SimpleNamespace(ClientSession=Mock(return_value=session)),
        'asyncio': asyncio, 'base64': base64, 're': re,
        'IMAGE_GENERATION_ENGINE': 'nano-banana', 'GEMINI_IMAGE_MODEL': MODEL,
        'GEMINI_API_KEY': 'synthetic-key', 'IMAGE_GENERATION_TIMEOUT': 120,
        '_mark_active_image_provider_succeeded': AsyncMock(),
    })
    asyncio.run(namespace['generate_image']('A blue bird 16:9', resolution=resolution))
    assert session.post.call_args.kwargs['json']['generationConfig']['imageConfig'] == {
        'imageSize': resolution, 'aspectRatio': '16:9',
    }


@pytest.mark.parametrize('resolution', [None, '2K', '4K', '8K', '16K'])
def test_handler_reserves_matching_tariff_and_queues_resolution(resolution):
    reservation = AsyncMock(return_value='synthetic-reservation')
    actor = Mock()
    pubsub = AsyncMock()
    pubsub.__aenter__.return_value = pubsub
    pubsub.get_message.return_value = {'data': 'END'}
    names = {'handle_generate_image', '_validate_image_resolution', '_image_billing_service_name'}
    namespace = load_functions('tools/generate_images.py', names, {
        'IMAGE_GENERATION_ENGINE': 'nano-banana', 'GEMINI_IMAGE_MODEL': MODEL,
        'IMAGE_GENERATION_TIMEOUT': 120, 'asyncio': asyncio, 'orjson': orjson,
        'secrets': secrets, 'time': time, 're': re, 'logger': Mock(),
        'is_whatsapp_conversation': AsyncMock(return_value=False),
        'get_runtime_request_url': Mock(return_value='https://example.test/'),
        'get_db_connection': Mock(return_value=AsyncMock()),
        'ensure_generation_headroom': AsyncMock(),
        'Cost': SimpleNamespace(get_media_generation_service=lambda name: (PRICES[name.rsplit('-', 1)[1]], 22)),
        'reserve_fixed_usage': reservation, 'refund_fixed_usage': AsyncMock(),
        'generate_image_task_actor': actor,
        'redis_client': SimpleNamespace(pubsub=Mock(return_value=pubsub)),
        'StorageQuotaExceededError': type('QuotaError', (Exception,), {}),
        'BillingReservationError': type('BillingError', (Exception,), {}),
        'InsufficientBalanceError': type('BalanceError', (Exception,), {}),
    })
    arguments = {'prompt': 'A contextual blue bird'}
    if resolution is not None:
        arguments['resolution'] = resolution

    async def consume():
        return [chunk async for chunk in namespace['handle_generate_image'](
            arguments, [], 'synthetic-model', 0, 100, '', 2,
            SimpleNamespace(id=1, can_generate_images=True), None,
            0, 0, 0, None, 1, None, '',
        )]

    chunks = asyncio.run(consume())
    if resolution == '16K':
        reservation.assert_not_awaited()
        actor.send.assert_not_called()
        assert 'resolution must be' in ''.join(chunks)
    else:
        expected = resolution or '1K'
        assert reservation.await_args.kwargs['amount'] == PRICES[expected]
        assert actor.send.call_args.args[-1] == expected
        assert actor.send.call_args.args[1] == arguments['prompt']


def test_legacy_provider_cannot_silently_ignore_higher_resolution():
    namespace = load_functions('tools/generate_images.py', {'_validate_image_resolution'}, {
        'IMAGE_GENERATION_ENGINE': 'gemini',
        'GEMINI_IMAGE_MODEL': 'gemini-2.5-flash-image',
    })
    with pytest.raises(ValueError, match='only supports the default'):
        namespace['_validate_image_resolution']('4K')


def test_consecutive_image_jobs_share_the_worker_event_loop():
    import dramatiq
    from dramatiq.brokers.stub import StubBroker
    from dramatiq.middleware import AsyncIO
    from functools import partial

    broker = StubBroker()
    middleware = AsyncIO()
    loops = []
    resolutions = []

    async def generation(*args):
        loops.append(asyncio.get_running_loop())
        resolutions.append(args[-1])
        assert not loops[0].is_closed()

    namespace = load_functions('tools/generate_images.py', {'generate_image_task_actor'}, {
        '__name__': __name__,
        'dramatiq': SimpleNamespace(actor=partial(dramatiq.actor, broker=broker)),
        'asyncio': asyncio,
        'generate_image_task': generation,
    })
    middleware.before_worker_boot(broker, None)
    try:
        actor = namespace['generate_image_task_actor']
        actor('channel', 'synthetic image', 1, 1, False, 'https://example.test', 'hold-1')
        actor('channel', 'synthetic image', 1, 1, False, 'https://example.test', 'hold-2', '4K')
        assert loops[0] is loops[1]
        assert resolutions == ['1K', '4K']
    finally:
        middleware.after_worker_shutdown(broker, None)
