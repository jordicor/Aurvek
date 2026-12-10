# tasks.py

from rediscfg import broker, redis_client
import dramatiq
import asyncio

# Import functions to generate and save PDF and MP3
#from tools import *
from tools import dramatiq_tasks

#from tools.perplexity import query_perplexity
from tools.download_pdf import generate_and_save_pdf
from tools.download_mp3 import generate_and_save_mp3


@dramatiq.actor(queue_name="default", max_retries=3, min_backoff=5_000,
                max_age=None, time_limit=28_860_000)
async def whatsapp_receipt_task(receipt_id: str):
    from integrations.whatsapp.durable import ReceiptHeld, WORKER_TIMEOUT
    from integrations.whatsapp.worker import run_receipt
    try:
        await asyncio.wait_for(run_receipt(receipt_id), timeout=WORKER_TIMEOUT)
    except ReceiptHeld as exc:
        if str(exc) not in {"sender_busy", "receipt_busy"}:
            raise
        # Waiting for the previous input does not create another operation.
        whatsapp_receipt_task.send_with_options(args=(receipt_id,), delay=5_000)


@dramatiq.actor(queue_name="default", max_retries=3, max_age=None)
async def recover_whatsapp_receipts_task(after: str | None = None):
    from integrations.whatsapp.durable import enqueue_pending
    result = await enqueue_pending(after=after)
    if result["next_cursor"]:
        recover_whatsapp_receipts_task.send(result["next_cursor"])

# Define task to generate PDFs
@dramatiq.actor
def generate_pdf_task(conversation_id: int, user_id: int, is_admin: bool, ui_language: str = "en",
                      application_job_id: str | None = None):
    import asyncio
    if application_job_id is not None:
        from integrations.applications.web_exports import run_export_job
        return asyncio.run(run_export_job("pdf", application_job_id, conversation_id, user_id, ui_language))
    asyncio.run(generate_and_save_pdf(conversation_id, user_id, is_admin, ui_language=ui_language))

# Define task to generate MP3s
@dramatiq.actor
def generate_mp3_task(conversation_id: int, user_id: int, is_admin: bool, ui_language: str = "en",
                      application_job_id: str | None = None):
    import asyncio
    if application_job_id is not None:
        from integrations.applications.web_exports import run_export_job
        return asyncio.run(run_export_job("mp3", application_job_id, conversation_id, user_id, ui_language))
    asyncio.run(generate_and_save_mp3(conversation_id, user_id, is_admin, ui_language=ui_language))


@dramatiq.actor(max_retries=5, min_backoff=10_000, max_backoff=300_000)
def download_elevenlabs_audio_task(conversation_id: int, session_id: str, user_id: int):
    import asyncio
    from integrations.elevenlabs.service import service as elevenlabs_service
    asyncio.run(elevenlabs_service.download_conversation_audio(conversation_id, session_id, user_id))


@dramatiq.actor(
    queue_name="default",
    max_retries=0,
    max_age=None,
    time_limit=28_800_000,
)
def retranscribe_voice_note_task(revision_id: int):
    """Create one long-form candidate without replacing chat text.

    A retained note can be several hours long, so this actor intentionally
    overrides the broker's five-minute age and ten-minute execution limits.
    """
    import asyncio
    from integrations.messaging_voice_notes.service import run_retranscription_job

    asyncio.run(run_retranscription_job(revision_id))


@dramatiq.actor(queue_name="gransabio", max_retries=0, max_age=None)
def gransabio_external_task(
    conversation_id: int,
    user_message_json: str,
    platform: str,
    platform_context_json: str,
    estimated_timeout: int,
    foreground_epoch: int | None = None,
):
    """Durable background task for GranSabio on external channels.

    max_age=None disables Dramatiq's AgeLimit middleware for this actor.
    The global AgeLimit (5 min) would silently discard messages if workers
    are temporarily busy. GranSabio pipelines are long-running.

    time_limit is set per-message via .send_with_options() to
    SESSION_TIMEOUT_CAP (28_800_000 ms = 8 hours).
    """
    import asyncio
    import orjson
    asyncio.run(_run_gransabio_external(
        conversation_id,
        orjson.loads(user_message_json),
        platform,
        orjson.loads(platform_context_json),
        estimated_timeout,
        foreground_epoch,
    ))


async def _run_gransabio_external(
    conversation_id,
    user_message,
    platform,
    platform_context,
    estimated_timeout,
    foreground_epoch=None,
):
    """Wrapper that creates a fresh httpx client for the Dramatiq worker.

    Dramatiq runs asyncio.run() per job, creating a NEW event loop each time.
    The module-level cached httpx client in gransabio_service is bound to the
    FastAPI event loop and MUST NOT be used here.
    """
    import httpx
    from gransabio_service import process_gransabio_external, _HTTP_CLIENT_KWARGS

    async with httpx.AsyncClient(**_HTTP_CLIENT_KWARGS) as client:
        await process_gransabio_external(
            conversation_id=conversation_id,
            user_id=0,  # Resolved inside process_gransabio_external from conversation
            user_message=user_message,
            platform=platform,
            platform_context=platform_context,
            http_client=client,
            estimated_timeout=estimated_timeout,
            foreground_epoch=foreground_epoch,
        )
