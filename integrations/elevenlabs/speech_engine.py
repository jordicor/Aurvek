"""ElevenLabs Speech Engine upstream, bound to one authorized interview."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import time
from collections.abc import Awaitable, Callable

from cryptography.exceptions import InvalidSignature
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import TypeAdapter

from integrations.applications.interview_turns import InterviewTurn, TurnHandler, Utterance


def verify_signature(header: str, *, engine: dict, url: str) -> bool:
    """Authenticate the upgrade using only the engine's server-fetched public keys."""
    def decode(value: str) -> bytes:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)

    if not header.startswith("Bearer ") or len(header) > 16000:
        return False
    try:
        # The ASGI service need not install the operator's signature backend.
        # An environment without it must reject the upgrade.
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA44PublicKey

        protected, body, signature = header[7:].split(".")
        metadata = json.loads(decode(protected))
        auth = engine["upstream_auth"]
        if metadata["alg"] != "ML-DSA-44" or metadata.get("crit"):
            return False
        key = next(k for k in auth["keys"] if k["kid"] == metadata["kid"]
                   and k["kty"] == "AKP" and k["alg"] == metadata["alg"])
        public = MLDSA44PublicKey.from_public_bytes(decode(key["pub"]))
        public.verify(decode(signature), f"{protected}.{body}".encode("ascii"))
        claims = json.loads(decode(body))
        now = time.time()
        return (
            claims["iss"] == auth["issuer"]
            and claims["workspace_id"] == auth["issuer"].rsplit("/", 1)[-1]
            and claims["sub"] == claims["speech_engine_id"] == engine["speech_engine_id"]
            and claims["aud"] == url == engine["speech_engine"]["ws_url"]
            and claims["exp"] > now - 60 and claims.get("iat", now) <= now + 60
            and claims.get("nbf", now) <= now + 60 and bool(claims["jti"])
        )
    except (ImportError, InvalidSignature, ValueError, KeyError, TypeError, AttributeError, StopIteration, binascii.Error):
        return False


History = TypeAdapter(list[Utterance])


class SpeechSession:
    """One upstream per server-minted conversation. A newer event supersedes pending speech."""

    def __init__(self, *, engine: dict, url: str, conversation_id: str, guide: str,
                 respond: TurnHandler, notify: Callable[[dict], Awaitable[None]]):
        self.engine = engine
        self.url = url
        self.conversation_id = conversation_id
        self.guide = guide
        self.respond = respond
        self.notify = notify
        self.duration = engine["conversation"]["max_duration_seconds"]
        self.started = 0.0
        self.history: list[Utterance] = []
        self.listening = False
        self.last_event = -1
        self.pending: asyncio.Task | None = None
        self.socket: WebSocket | None = None
        self.used = False
        self.refused = False
        self.completed = False

    def interrupt(self) -> bool:
        # Keep the cancelled task in serve() until its GranSabio stop completes.
        task, self.pending = self.pending, None
        return task is not None and task.cancel()

    async def _silence(self, event_id: int) -> None:
        if self.socket:
            await self.socket.send_json({"type": "agent_response", "event_id": event_id,
                                         "content": "", "is_final": True})

    async def set_listening(self, enabled: bool) -> None:
        if self.listening == enabled:
            return
        self.listening = enabled
        if enabled and self.interrupt():
            await self._silence(self.last_event)
        await self.notify({"type": "listening", "enabled": enabled})

    async def _reply(self, event_id: int) -> None:
        try:
            remaining = max(0, self.duration - int(time.monotonic() - self.started))
            answer = await self.respond(InterviewTurn(
                guide=self.guide, history=self.history, remaining_seconds=remaining,
                duration_seconds=self.duration,
            ))
            if self.listening or event_id != self.last_event or not self.socket:
                return
            if answer.action == "refuse_contact":
                # Never let another utterance cancel a durable do-not-contact decision.
                self.refused = True
                self.pending = None
            await self.notify({"type": "answer", "action": answer.action, "event": event_id})
            if event_id != self.last_event or not self.socket:
                return
            self.pending = None
            await self.socket.send_json({"type": "agent_response", "event_id": event_id,
                                         "content": answer.reply, "is_final": False})
            await self._silence(event_id)
        except Exception:
            # Provider failures can carry private text. Only report the failed turn.
            await self.notify({"type": "error"})

    async def serve(self, socket: WebSocket) -> None:
        signature = socket.headers.get("x-elevenlabs-speech-engine-signature", "")
        if self.used or self.socket or not verify_signature(signature, engine=self.engine, url=self.url):
            await socket.close(code=1008)
            return
        self.socket = socket
        tasks: set[asyncio.Task] = set()
        try:
            await socket.accept()
            hello = await asyncio.wait_for(socket.receive_json(), timeout=6)
            if hello.get("type") != "init" or hello.get("conversation_id") != self.conversation_id:
                await socket.close(code=1008)
                return
            self.used = True
            self.started = time.monotonic()
            await socket.send_json({"type": "init_ack", "auth_scheme": "ml-dsa-44"})
            await self.notify({"type": "connected"})
            async with asyncio.timeout(self.duration + 10):
                while True:
                    message = await socket.receive_json()
                    kind = message["type"]
                    if kind == "ping":
                        await socket.send_json({"type": "pong"})
                    elif kind == "close":
                        self.completed = True
                        break
                    elif kind == "error":
                        await self.notify({"type": "error"})
                        break
                    elif kind == "user_transcript":
                        if self.refused:
                            continue
                        event = message["event_id"]
                        if type(event) is not int or event <= self.last_event:
                            continue
                        self.interrupt()
                        self.last_event = event
                        self.history = History.validate_python(message["user_transcript"])
                        await self.notify({"type": "transcript", "event": event,
                                           "turns": [m.model_dump() for m in self.history]})
                        if self.listening or not self.history or self.history[-1].role != "user":
                            await self._silence(event)
                            continue
                        self.pending = asyncio.create_task(self._reply(event))
                        tasks.add(self.pending)
                        self.pending.add_done_callback(tasks.discard)
        except WebSocketDisconnect:
            pass
        except (TimeoutError, KeyError, ValueError, TypeError):
            await self.notify({"type": "error"})
        finally:
            self.interrupt()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self.socket = None
            if self.used:
                await self.notify({"type": "closed"})
