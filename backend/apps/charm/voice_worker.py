"""Local LiveKit voice worker: WebRTC, local speech, DeepSeek, and Hindsight.

Run this in its own Python environment. The agent's GPT-Live voice route is
left available while the LiveKit client is being connected and evaluated.
"""

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import openai as openai_sdk
from dotenv import load_dotenv
from hindsight_client import Hindsight
from livekit.agents import APIConnectOptions, Agent, AgentServer, AgentSession, ChatMessage, JobContext, JobProcess, cli, llm, text_transforms
from livekit.agents.voice.agent_session import SessionConnectOptions
from livekit.plugins import openai, silero

from local_voice_auth import make_worker_bearer

logger = logging.getLogger("charm.voice.local")
load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)

SPOKEN_REPLACEMENTS = {"...": ". ", "…": ". ", "•": " ",
                       "*": "", "#": "", "`": ""}

INSTRUCTIONS = """You are Charm. Speak naturally in the customer's language.
The local Charm server owns the AI instructions, account tools, permissions, and
device-state verification. Its response is for spoken playback.
"""


def turn_language(text, fallback):
    """Choose the local voice from the user's words, including code-switched calls."""
    arabic = sum("\u0621" <= char <= "\u064a" for char in text)
    english = sum("a" <= char.lower() <= "z" for char in text)
    if arabic > english:
        return "ar"
    if english > arabic:
        return "en"
    return fallback


def tts_options(language):
    if language == "ar":
        return {"model": os.getenv("CHARM_TTS_MODEL_AR", "tts-1-hd"), "voice": "kareem"}
    return {"model": os.getenv("CHARM_TTS_MODEL_EN", "tts-1"), "voice": "lessac"}


def config():
    required = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError("Missing voice worker settings: " + ", ".join(missing))
    speech_url = os.getenv("CHARM_SPEECH_URL", "http://127.0.0.1:8001/v1").rstrip("/")
    parsed = urlsplit(speech_url)
    try:
        port = parsed.port
    except ValueError:
        port = None
    if (speech_url != speech_url.strip() or parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or not port or parsed.username or parsed.password or parsed.query
            or parsed.fragment or parsed.path != "/v1"):
        raise RuntimeError("Local speech URL must use loopback during this device trial")
    return speech_url


def agent_base_url():
    """Only the colocated Django server may receive the dispatch bearer."""
    url = os.getenv("CHARM_LOCAL_AGENT_URL",
                    "http://127.0.0.1:8100/design-preview/charm/voice/local/agent/v1").rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not parsed.path.endswith("/voice/local/agent/v1")):
        raise RuntimeError("Local agent URL must point to the loopback Charm voice bridge")
    return url


def make_loopback_client(base_url, api_key):
    """Keep local speech and the room credential off proxies and redirects."""
    return openai_sdk.AsyncClient(
        api_key=api_key, base_url=base_url, max_retries=0,
        http_client=httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                      timeout=httpx.Timeout(45.0)),
    )


def make_server_client(base_url, worker_token):
    return make_loopback_client(base_url, worker_token)


async def cancel_previous_turn(base_url, worker_token):
    """Invalidate older server turns before this utterance can issue a write."""
    cancel_url = base_url.removesuffix("/v1") + "/cancel/"
    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
        response = await client.post(cancel_url,
                                     headers={"Authorization": "Bearer " + worker_token})
        response.raise_for_status()


class CharmServerLLM(openai.LLM):
    """Send LiveKit's unique user-turn ID for safe server-side deduplication."""

    def chat(self, *, chat_ctx, **kwargs):
        user_turn = next((item for item in reversed(chat_ctx.messages())
                          if isinstance(item, llm.ChatMessage) and item.role == "user"), None)
        if user_turn is None or not isinstance(user_turn.id, str):
            raise ValueError("A completed customer turn is required")
        extra = dict(kwargs.pop("extra_kwargs", {}) or {})
        extra["user"] = user_turn.id
        return super().chat(chat_ctx=chat_ctx, extra_kwargs=extra, **kwargs)


def memory_bank(user_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", user_id or ""):
        raise ValueError("Invalid user ID in LiveKit dispatch")
    return "charm-user-" + user_id


class CharmAgent(Agent):
    def __init__(self, language, base_url, worker_token):
        super().__init__(instructions=INSTRUCTIONS + "\nInitial language: " + language +
                         ". Follow the language of each new customer turn.")
        self.spoken_language = language
        self.base_url = base_url
        self.worker_token = worker_token
        self.cancel_task = None

    def on_user_speaking(self):
        if self.cancel_task is None or self.cancel_task.done():
            self.cancel_task = asyncio.create_task(cancel_previous_turn(
                self.base_url, self.worker_token))

    async def on_user_turn_completed(self, turn_ctx, new_message):
        # The speech-start signal normally completes while STT is running.
        # Waiting here prevents the next model turn racing its cancellation.
        if self.cancel_task is None:
            self.on_user_speaking()
        try:
            await self.cancel_task
        except Exception as exc:
            logger.warning("Local voice turn cancellation unavailable: %s", type(exc).__name__)
            raise RuntimeError("Local voice cancellation unavailable") from None
        finally:
            self.cancel_task = None
        language = turn_language(new_message.text_content, self.spoken_language)
        if language != self.spoken_language:
            # The local Piper models are separate voices. LiveKit's OpenAI TTS
            # snapshots these options per utterance, so an interrupted older
            # reply keeps its original voice while the next reply switches.
            self.session.tts.update_options(**tts_options(language))
            self.spoken_language = language


# The SDK's production default prewarms 28 processes. On the development
# computer that competes with STT/TTS and makes the call itself sluggish.
server = AgentServer(host="127.0.0.1", num_idle_processes=2)


def prewarm(proc: JobProcess):
    # The default 50 ms / 0.5 threshold fires on short room sounds and
    # distant conversation. Require a more sustained, closer speech signal.
    proc.userdata["vad"] = silero.VAD.load(
        min_speech_duration=0.35, min_silence_duration=0.55,
        activation_threshold=0.70,
    )


server.setup_fnc = prewarm


@server.rtc_session(agent_name="charm-local")
async def entrypoint(ctx: JobContext):
    speech_url = config()
    base_url = agent_base_url()
    metadata = json.loads(ctx.job.metadata or "{}")
    if metadata.get("room") != ctx.room.name:
        raise ValueError("LiveKit dispatch room does not match the connected room")
    user_id = str(metadata.get("user_id", ""))
    bank = memory_bank(user_id)
    worker_token = make_worker_bearer(user_id, ctx.room.name,
                                      os.environ["LIVEKIT_API_SECRET"])
    language = "ar" if metadata.get("language") == "ar" else "en"
    memory_url = os.getenv("HINDSIGHT_URL", "").strip()
    memory = Hindsight(base_url=memory_url, api_key=os.getenv("HINDSIGHT_API_KEY") or None,
                       timeout=4, max_attempts=1) if memory_url else None
    transcript = []
    # Connect to the room while the memory bank is checked; these are
    # independent startup operations and neither needs to delay the other.
    connect_task = asyncio.create_task(ctx.connect())
    if memory:
        try:
            await asyncio.wait_for(memory.acreate_bank(bank_id=bank), timeout=1.0)
        except Exception as exc:
            logger.warning("Hindsight bank unavailable: %s", type(exc).__name__)
            await memory.aclose()
            memory = None

    # The OpenAI-compatible plugin otherwise inherits HTTP_PROXY/HTTPS_PROXY.
    llm_client = make_server_client(base_url, worker_token)
    speech_client = make_loopback_client(speech_url, "local-speech")
    session = AgentSession(
        stt=openai.STT(model=os.getenv("CHARM_STT_MODEL", "Systran/faster-whisper-large-v3"),
                       language=language, detect_language=True,
                       use_realtime=False, client=speech_client),
        # The same Django agent loop used by chat handles DeepSeek, tools,
        # account scope, and grounded command receipts. The worker never
        # receives the provider key; one loopback hop adds no model call.
        llm=CharmServerLLM(model="charm-agent", client=llm_client),
        tts=openai.TTS(**tts_options(language), client=speech_client,
                       response_format="wav"),
        vad=ctx.proc.userdata["vad"],
        tts_text_transforms=[
            "filter_markdown", "filter_emoji",
            text_transforms.replace(SPOKEN_REPLACEMENTS),
        ],
        turn_handling={
            "turn_detection": "vad",
            "endpointing": {"min_delay": 0.55},
            "interruption": {
                "mode": "vad", "min_duration": 0.9, "min_words": 2,
                "resume_false_interruption": True,
            },
        },
        conn_options=SessionConnectOptions(
            llm_conn_options=APIConnectOptions(timeout=45.0, max_retry=0)),
    )
    agent = CharmAgent(language, base_url, worker_token)

    @session.on("user_state_changed")
    def invalidate_interrupted_turn(event):
        if event.new_state == "speaking":
            agent.on_user_speaking()

    @session.on("conversation_item_added")
    def remember_turn(event):
        item = event.item
        if isinstance(item, ChatMessage) and item.role in ("user", "assistant"):
            content = item.text_content.strip()
            if content:
                transcript.append((item.role, content[:4000]))

    async def retain_on_shutdown():
        try:
            if memory and any(role == "user" for role, _ in transcript):
                # Hindsight is a semantic index of the customer's statements,
                # not proof that an assistant claim or requested action was
                # correct. This local trial does not archive exact dialogue.
                lines = [f"Customer request (not proof of completion): {text}"
                         for role, text in transcript[-40:] if role == "user"]
                await asyncio.wait_for(memory.aretain(
                    bank_id=bank, content="\n".join(lines)[:20000],
                    context="Charm live voice customer statements; assistant output unverified",
                    document_id=ctx.room.name,
                    retain_async=True,
                ), timeout=8)
        except Exception as exc:
            logger.warning("Hindsight retain unavailable: %s", type(exc).__name__)
        finally:
            if memory:
                await memory.aclose()

    ctx.add_shutdown_callback(retain_on_shutdown)
    ctx.add_shutdown_callback(llm_client.close)
    ctx.add_shutdown_callback(speech_client.close)
    await connect_task
    await session.start(room=ctx.room, agent=agent)
    session.say("مرحباً، أنا شارم. كيف أساعدك؟" if language == "ar"
                else "Hi, I'm Charm. How can I help?", allow_interruptions=True)


if __name__ == "__main__":
    config()
    cli.run_app(server)
