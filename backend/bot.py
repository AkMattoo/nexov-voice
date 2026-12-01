"""Pipecat voice agent: mic -> Silero VAD -> ElevenLabs STT -> LLM (Gemini, Groq fallback) -> ElevenLabs TTS.

Latency design (target: < 1.5 s from end of caller speech to first audio):
  1. Availability lives in the prompt, so "when is Dr. X free?" is ONE LLM call, not tool + second call.
  2. Booking / rescheduling / cancelling speak a fixed confirmation and skip the follow-up LLM call.
  3. Streaming STT + short VAD stop, so the transcript is ready almost as soon as the caller stops.
  4. Gemini -> Groq automatic failover on quota / overload errors, so a 429 never stalls the call.
  5. Every turn's latency is measured and sent to the dashboard.
"""

import os
import re
import time
import uuid
from datetime import date, datetime

import aiohttp
from loguru import logger

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    ErrorFrame,
    FunctionCallResultProperties,
    LLMContextFrame,
    LLMRunFrame,
    LLMUpdateSettingsFrame,
    TTSSpeakFrame,
)
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.llm_switcher import LLMSwitcher
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.service_switcher import ServiceSwitcherStrategyManual
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.processors.frameworks.rtvi.frames import RTVIServerMessageFrame
from pipecat.services.elevenlabs.stt import ElevenLabsRealtimeSTTService, ElevenLabsSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.tts_service import TextAggregationMode
from pipecat.services.settings import LLMSettings
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import TransportParams
from pipecat.turns.user_stop.speech_timeout_user_turn_stop_strategy import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

import db
from summary import summarize

# Timing lines also go to latency.log (plain UTF-8), so they're easy to read on any OS.
logger.add(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "latency.log"),
    filter=lambda r: r["extra"].get("lat") is True,
    format="{time:HH:mm:ss} {message}",
    encoding="utf-8",
)
latlog = logger.bind(lat=True)


# ----------------------------------------------------------------- prompt

RULES = """You are Maya, the voice receptionist at Nexov Health Clinic, on a phone call.
Today is {today_long} ({today}).

You can tell callers when doctors are free, and book, reschedule or cancel appointments.

OPEN SLOTS (live, complete and always current; times are 24h, dates in brackets are ISO):
{slots}

Answer availability questions straight from OPEN SLOTS. Never invent a slot. Offer two or three
options, not the whole list. If the caller describes a problem, suggest the matching speciality.

Safety first: for an emergency (chest pain, trouble breathing, stroke signs, heavy bleeding, fainting,
severe allergic reaction, thoughts of self-harm) call flag_urgent_case with emergency=true, tell them
to call 112 or go to the nearest emergency room now, and do not book. For urgent but non-emergency
problems call flag_urgent_case with emergency=false, then offer the earliest slot.

The caller is identified only by the phone number they say. Before booking, rescheduling or
cancelling, read the number back in two groups (e.g. "98765, 43210") and wait for a yes.
For a booking you also need their name. Resolve "tomorrow" or "Friday" to an ISO date yourself.

Always reply in English only, even if the caller mixes in another language or a word is
transcribed oddly. If the caller clearly speaks another language, say politely in English that
you can help in English.

This is speech: one or two short sentences, one question at a time, warm and calm.
No lists, markdown or symbols. Say times naturally, like "ten thirty a.m."."""


def system_prompt() -> str:
    today = date.today()
    return RULES.format(
        today_long=today.strftime("%A, %d %B %Y"), today=today.isoformat(), slots=db.snapshot()
    )


PHONE = {"type": "string", "description": "Caller's 10-digit phone number, digits only"}
CONFIRMED = {"type": "boolean", "description": "True only after the caller confirmed the read-back"}

TOOLS = ToolsSchema(
    standard_tools=[
        FunctionSchema(
            name="book_appointment",
            description="Book a slot from OPEN SLOTS. Only after the caller confirmed their phone number.",
            properties={
                "phone": PHONE, "phone_confirmed": CONFIRMED,
                "patient_name": {"type": "string"},
                "doctor_name": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "time": {"type": "string", "description": "24h HH:MM"},
            },
            required=["phone", "phone_confirmed", "patient_name", "doctor_name", "date", "time"],
        ),
        FunctionSchema(
            name="reschedule_appointment",
            description="Move the caller's existing appointment to another slot from OPEN SLOTS.",
            properties={
                "phone": PHONE, "phone_confirmed": CONFIRMED,
                "new_date": {"type": "string", "description": "YYYY-MM-DD"},
                "new_time": {"type": "string", "description": "24h HH:MM"},
                "doctor_name": {"type": "string", "description": "Only if switching doctor"},
                "appointment_id": {"type": "string", "description": "Only if the caller has several"},
            },
            required=["phone", "phone_confirmed", "new_date", "new_time"],
        ),
        FunctionSchema(
            name="cancel_appointment",
            description="Cancel the caller's appointment, found by phone number.",
            properties={
                "phone": PHONE, "phone_confirmed": CONFIRMED,
                "appointment_id": {"type": "string", "description": "Only if the caller has several"},
            },
            required=["phone", "phone_confirmed"],
        ),
        FunctionSchema(
            name="flag_urgent_case",
            description="Flag an urgent or emergency symptom so front-desk staff see it immediately.",
            properties={
                "symptom": {"type": "string", "description": "Short description in the caller's words"},
                "emergency": {"type": "boolean"},
            },
            required=["symptom", "emergency"],
        ),
    ]
)

# Skip the follow-up LLM call after a successful write: speak a fixed line instead.
NO_FOLLOWUP = FunctionCallResultProperties(run_llm=False)


# ----------------------------------------------------------------- per-call state

class Call:
    def __init__(self):
        self.id = "C" + uuid.uuid4().hex[:6].upper()
        self.started = time.time()
        self.started_at = datetime.now().isoformat(timespec="seconds")
        self.events: list[dict] = []
        self.outcomes: list[str] = []
        self.latencies: list[float] = []
        self.phone: str | None = None
        self.urgent: str | None = None
        self.worker: PipelineWorker | None = None
        self.context: LLMContext | None = None
        self.archive: list = []  # messages trimmed out of the LLM context
        self.llm_name = ""

    def log(self, kind: str, **data):
        self.events.append({"t": round(time.time() - self.started, 1), "kind": kind, **data})


WORD_DIGITS = {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
               "six": "6", "seven": "7", "eight": "8", "nine": "9"}


def _digits(text: str) -> str:
    """All digits in a turn, including spelled-out ones ("nine eight seven..." or "double five")."""
    words = re.findall(r"[a-z]+|\d", (text or "").lower())
    out, i = [], 0
    while i < len(words):
        w = words[i]
        if w in ("double", "triple") and i + 1 < len(words) and words[i + 1] in WORD_DIGITS:
            out.append(WORD_DIGITS[words[i + 1]] * (2 if w == "double" else 3)); i += 2; continue
        if w.isdigit():
            out.append(w)
        elif w in WORD_DIGITS:
            out.append(WORD_DIGITS[w])
        i += 1
    return "".join(out)


YES = re.compile(r"\b(yes|yeah|yep|yup|correct|right|haan|ha|ji|sure|ok|okay|that's it|thats it)\b", re.I)


def confirmed_on_server(call: Call, phone: str) -> bool:
    """Server-side check that the read-back really happened.

    The LLM's phone_confirmed flag isn't trusted on its own: we look in the conversation for an
    agent turn that contains the number, followed by a caller turn that says yes.
    """
    want = db.normalize_phone(phone)
    if len(want) != 10 or not call.context:
        return False
    msgs = transcript_of(call.context, call.archive)
    for i, m in enumerate(msgs):
        if m["role"] == "agent" and want in _digits(m["text"]):
            if any(n["role"] == "caller" and YES.search(n["text"]) for n in msgs[i + 1:]):
                return True
    return False


def _guard(call: Call, a: dict) -> dict | None:
    if not a.get("phone_confirmed") or not confirmed_on_server(call, a.get("phone", "")):
        return {"ok": False, "error": "Read the full phone number back to the caller and wait for a yes first."}
    return None


def _spoken_when(result: dict) -> str:
    return result["when"].replace(":00 ", " ").replace(" at ", " at ")


def make_handlers(call: Call):
    async def notify(payload: dict):
        if call.worker:
            await call.worker.queue_frames([RTVIServerMessageFrame(data={**payload, "call_id": call.id})])

    async def refresh_slots():
        # Keep the prompt's OPEN SLOTS in sync after any booking change.
        if call.worker:
            await call.worker.queue_frames([
                LLMUpdateSettingsFrame(
                    delta=LLMSettings(system_instruction=system_prompt()), reach_inactive_services=True
                )
            ])

    async def speak(params: FunctionCallParams, text: str):
        await params.llm.push_frame(TTSSpeakFrame(text))

    async def book_appointment(params: FunctionCallParams):
        a = params.arguments
        await notify({"type": "tool", "name": "book_appointment", "args": a})
        result = _guard(call, a) or db.book(
            a.get("phone", ""), a.get("doctor_name", ""), a.get("date", ""), a.get("time", ""),
            a.get("patient_name", ""),
        )
        if not result.get("ok"):
            call.log("failed", tool="book", reason=result.get("error"))
            return await params.result_callback(result)
        call.phone = result["phone"]
        call.outcomes.append("booked")
        call.log("booked", id=result["appointment_id"], doctor=result["doctor"], when=result["when"])
        await notify({"type": "booked", "appointment": result})
        await speak(params, f"Done. You're booked with {result['doctor']} on {_spoken_when(result)}. "
                            "Is there anything else I can help with?")
        await params.result_callback(result, properties=NO_FOLLOWUP)
        await refresh_slots()

    async def reschedule_appointment(params: FunctionCallParams):
        a = params.arguments
        await notify({"type": "tool", "name": "reschedule_appointment", "args": a})
        result = _guard(call, a) or db.reschedule(
            a.get("phone", ""), a.get("appointment_id"), a.get("doctor_name"),
            a.get("new_date", ""), a.get("new_time", ""),
        )
        if not result.get("ok"):
            call.log("failed", tool="reschedule", reason=result.get("error"))
            return await params.result_callback(result)
        call.phone = result["phone"]
        call.outcomes.append("rescheduled")
        call.log("rescheduled", id=result["appointment_id"], doctor=result["doctor"],
                 when=result["when"], previous=result.get("previous"))
        await notify({"type": "rescheduled", "appointment": result})
        await speak(params, f"All set. I've moved you to {_spoken_when(result)} with {result['doctor']}. "
                            "Anything else?")
        await params.result_callback(result, properties=NO_FOLLOWUP)
        await refresh_slots()

    async def cancel_appointment(params: FunctionCallParams):
        a = params.arguments
        await notify({"type": "tool", "name": "cancel_appointment", "args": a})
        result = _guard(call, a) or db.cancel(a.get("phone", ""), a.get("appointment_id"))
        if not result.get("ok"):
            call.log("failed", tool="cancel", reason=result.get("error"))
            return await params.result_callback(result)
        call.phone = result["phone"]
        call.outcomes.append("cancelled")
        call.log("cancelled", id=result["appointment_id"], doctor=result["doctor"], when=result["when"])
        await notify({"type": "cancelled", "appointment": result})
        await speak(params, f"Your appointment with {result['doctor']} on {_spoken_when(result)} is cancelled. "
                            "Anything else?")
        await params.result_callback(result, properties=NO_FOLLOWUP)
        await refresh_slots()

    async def flag_urgent_case(params: FunctionCallParams):
        a = params.arguments
        level = "emergency" if a.get("emergency") else "urgent"
        call.urgent = f"{level}: {a.get('symptom', '')}"
        call.log("urgent", level=level, symptom=a.get("symptom"))
        await notify({"type": "urgent", "level": level, "symptom": a.get("symptom")})
        advice = ("Tell the caller to call 112 or go to the nearest emergency room now. Do not book."
                  if level == "emergency" else "Offer the earliest open slot with the right doctor.")
        await params.result_callback({"ok": True, "flagged": level, "next": advice})

    def safe(fn):
        async def wrapper(params: FunctionCallParams):
            try:
                await fn(params)
            except Exception as e:
                logger.exception(f"Tool {fn.__name__} failed")
                call.log("failed", tool=fn.__name__, reason=str(e))
                try:
                    await params.result_callback({"ok": False, "error": "System error. Apologise and try once more."})
                except Exception:
                    pass
        return wrapper

    return {k: safe(v) for k, v in {
        "book_appointment": book_appointment,
        "reschedule_appointment": reschedule_appointment,
        "cancel_appointment": cancel_appointment,
        "flag_urgent_case": flag_urgent_case,
    }.items()}


# ----------------------------------------------------------------- LLMs

def build_llms() -> list:
    """Ordered LLM chain for the failover switcher.

    Default (LLM_PROVIDER=groq): Groq main model -> Groq backup model -> Gemini.
    Groq's free-tier rate limits are per model, so a second Groq model is an instant,
    equally fast backup. Gemini is last, with short timeouts so it can't stall a turn.
    """
    prompt = system_prompt()
    timeout = float(os.getenv("LLM_TIMEOUT", "4"))
    chain: dict[str, object] = {}

    if os.getenv("GROQ_API_KEY"):
        from pipecat.services.groq.llm import GroqLLMService

        class FastFailGroq(GroqLLMService):
            """Groq client with no automatic retries and a short timeout.

            The OpenAI-compatible client normally waits and retries on 429s, which turned a
            rate limit into a 5-12 s silence. Failing fast lets the switcher move on.
            """

            def create_client(self, *args, **kwargs):
                return super().create_client(*args, **kwargs).with_options(max_retries=0, timeout=timeout)

        def groq(model: str):
            # gpt-oss models "think" before answering; keep that to a minimum for voice.
            extra = {"reasoning_effort": "low"} if "gpt-oss" in model else {}
            return FastFailGroq(
                api_key=os.environ["GROQ_API_KEY"],
                settings=GroqLLMService.Settings(model=model, system_instruction=prompt, extra=extra),
            )

        chain["groq"] = groq(os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"))
        backup = os.getenv("GROQ_BACKUP_MODEL", "llama-3.1-8b-instant")
        if backup:
            chain["groq-backup"] = groq(backup)

    if os.getenv("GOOGLE_API_KEY"):
        from pipecat.services.google.llm import GoogleLLMService

        kw = {"system_instruction": prompt}
        if os.getenv("GEMINI_MODEL"):
            kw["model"] = os.environ["GEMINI_MODEL"]
        chain["gemini"] = GoogleLLMService(
            api_key=os.environ["GOOGLE_API_KEY"],
            settings=GoogleLLMService.Settings(**kw),
            stream_idle_timeout_secs=timeout,
            retry_timeout_secs=timeout,
        )

    if not chain:
        raise RuntimeError("Set GROQ_API_KEY and/or GOOGLE_API_KEY in backend/.env")
    first = os.getenv("LLM_PROVIDER", "groq").lower()
    order = sorted(chain, key=lambda k: 0 if k == first else 1)
    logger.info(f"LLM chain: {' -> '.join(order)}")
    return [chain[k] for k in order]


QUOTA_ERR = re.compile(
    r"429|404|500|502|503|504|RESOURCE_EXHAUSTED|UNAVAILABLE|DEADLINE|quota|rate.?limit|overloaded|high demand"
    r"|timeout|timed out|connect|does not exist|model_not_found|no longer do its job",
    re.I,
)


class QuotaFailover(ServiceSwitcherStrategyManual):
    """Switch to the backup LLM as soon as the active one is rate-limited or overloaded.

    Pipecat's built-in failover only fires when a service becomes unusable; a free-tier 429 doesn't,
    so the call would just stall. This strategy treats quota/overload errors as a reason to switch.
    """

    async def handle_error(self, error: ErrorFrame):
        if not QUOTA_ERR.search(str(error.error)):
            return None
        current = self._services.index(self._active_service)
        nxt = self._services[(current + 1) % len(self._services)]
        if nxt is self._active_service:
            return None
        logger.warning(f"LLM failover: {self._active_service.name} -> {nxt.name} ({str(error.error)[:80]})")
        return await self._set_active_if_available(nxt)


# ----------------------------------------------------------------- context trimming

class ContextTrimmer(FrameProcessor):
    """Send only the recent conversation to the LLM.

    Every request carries the full prompt plus history, so long calls hit Groq's free-tier
    tokens-per-minute limit and get slower to process. We keep the last MAX_TURN_MESSAGES
    messages (cut at a caller turn so tool calls stay paired) and archive the rest for the
    call log and the phone-confirmation check.
    """

    def __init__(self, call: "Call", keep: int):
        super().__init__()
        self.call, self.keep = call, keep

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame):
            msgs = frame.context.get_messages()
            if len(msgs) > self.keep:
                cut = len(msgs) - self.keep
                while cut < len(msgs) and not (isinstance(msgs[cut], dict) and msgs[cut].get("role") == "user"):
                    cut += 1
                if 0 < cut < len(msgs):
                    self.call.archive.extend(msgs[:cut])
                    frame.context.set_messages(msgs[cut:])
        await self.push_frame(frame, direction)


# ----------------------------------------------------------------- call

def transcript_of(context: LLMContext, archive: list | None = None) -> list[dict]:
    out = []
    for m in list(archive or []) + list(context.get_messages()):
        role = m.get("role") if isinstance(m, dict) else None
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        text = (content or "").strip()
        if text and not text.startswith("(The call just connected"):
            out.append({"role": "caller" if role == "user" else "agent", "text": text})
    return out


async def run_bot(connection: SmallWebRTCConnection):
    call = Call()
    transport = SmallWebRTCTransport(
        webrtc_connection=connection,
        params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
    )

    async with aiohttp.ClientSession() as session:
        if os.getenv("STT_MODE", "realtime") == "segmented":
            stt = ElevenLabsSTTService(
                api_key=os.environ["ELEVENLABS_API_KEY"], aiohttp_session=session,
                settings=ElevenLabsSTTService.Settings(language=Language.EN),
            )
        else:
            stt = ElevenLabsRealtimeSTTService(
                api_key=os.environ["ELEVENLABS_API_KEY"],
                settings=ElevenLabsRealtimeSTTService.Settings(
                    language=Language.EN,  # no auto-detect: stops short sounds being heard as Hindi etc.
                    keyterms=[d["name"].replace("Dr. ", "") for d in db.list_doctors()] + ["Nexov"],
                ),
            )
        # Stream LLM tokens straight into ElevenLabs instead of waiting for a full sentence
        # (Pipecat's sentence mode adds ~0.2-0.3 s; ElevenLabs buffers tokens well on its side).
        tts = ElevenLabsTTSService(
            text_aggregation_mode=(
                TextAggregationMode.SENTENCE if os.getenv("TTS_MODE") == "sentence" else TextAggregationMode.TOKEN
            ),
            api_key=os.environ["ELEVENLABS_API_KEY"],
            settings=ElevenLabsTTSService.Settings(
                voice=os.getenv("ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL"), language=Language.EN
            ),
        )

        llms = build_llms()
        llm = LLMSwitcher(llms=llms, strategy_type=QuotaFailover) if len(llms) > 1 else llms[0]
        for name, handler in make_handlers(call).items():
            llm.register_function(name, handler)

        context = LLMContext(
            messages=[{"role": "user", "content": "(The call just connected. Greet the caller in one short sentence.)"}],
            tools=TOOLS,
        )
        call.context = context
        # Turn detection. Pipecat's default is the Smart Turn model, which waits to judge whether the
        # caller has really finished; that cost ~0.3-0.8 s per turn. For short booking answers a plain
        # silence timeout after the last transcript is faster. TURN_MODE=smart restores the default.
        if os.getenv("TURN_MODE", "fast") == "smart":
            aggregators = LLMContextAggregatorPair(context)
        else:
            aggregators = LLMContextAggregatorPair(
                context,
                user_params=LLMUserAggregatorParams(
                    user_turn_strategies=UserTurnStrategies(
                        stop=[SpeechTimeoutUserTurnStopStrategy(
                            user_speech_timeout=float(os.getenv("TURN_TIMEOUT", "0.2"))
                        )]
                    )
                ),
            )
        vad = VADProcessor(
            vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=float(os.getenv("VAD_STOP_SECS", "0.3"))))
        )

        pipeline = Pipeline([
            transport.input(), vad, stt, aggregators.user(),
            ContextTrimmer(call, keep=int(os.getenv("MAX_TURN_MESSAGES", "10"))),
            llm, tts, transport.output(), aggregators.assistant(),
        ])

        latency = UserBotLatencyObserver()
        worker = PipelineWorker(pipeline, params=PipelineParams(enable_metrics=True), observers=[latency])
        call.worker = worker

        @latency.event_handler("on_latency_measured")
        async def on_latency(_obs, secs: float):
            call.latencies.append(round(secs, 3))
            latlog.info(f"[{call.id}] reply in {secs:.2f}s")
            await worker.queue_frames([RTVIServerMessageFrame(data={"type": "latency", "secs": round(secs, 3)})])

        @latency.event_handler("on_latency_breakdown")
        async def on_breakdown(_obs, b):
            parts = {t.processor.split("#")[0]: round(t.duration_secs, 3) for t in b.ttfb}
            latlog.info(f"[{call.id}]   breakdown: " + " | ".join(f"{k.replace('Service','')} {v:.2f}s" for k, v in parts.items()))
            await worker.queue_frames([RTVIServerMessageFrame(data={"type": "latency_breakdown", "ttfb": parts})])

        if isinstance(llm, LLMSwitcher):
            @llm.strategy.event_handler("on_service_switched")
            async def on_switched(_strategy, service):
                call.log("failover", to=service.name)
                await worker.queue_frames([
                    RTVIServerMessageFrame(data={"type": "failover", "to": service.name.split("#")[0]}),
                    LLMRunFrame(),  # retry the turn that failed on the new LLM
                ])

        @transport.event_handler("on_client_connected")
        async def on_connected(_transport, _client):
            logger.info(f"Caller connected ({call.id})")
            await worker.queue_frames([LLMRunFrame()])

        @transport.event_handler("on_client_disconnected")
        async def on_disconnected(_transport, _client):
            logger.info(f"Caller disconnected ({call.id})")
            await worker.cancel()

        runner = PipelineRunner(handle_sigint=False)
        await runner.add_workers(worker)
        try:
            await runner.run()
        finally:
            await finish_call(call, context)


async def finish_call(call: Call, context: LLMContext):
    transcript = transcript_of(context, call.archive)
    if not transcript:
        return
    outcome = call.outcomes[-1] if call.outcomes else ("urgent" if call.urgent else "no action")
    summary = await summarize(transcript, outcome)
    lat = call.latencies[1:] or call.latencies  # first turn includes connection warm-up
    if lat:
        latlog.info(f"[{call.id}] CALL SUMMARY avg {sum(lat)/len(lat):.2f}s | best {min(lat):.2f}s | worst {max(lat):.2f}s | {len(lat)} replies")
        call.log("latency", avg=round(sum(lat) / len(lat), 2), best=min(lat), worst=max(lat), turns=len(lat))
    db.save_call({
        "id": call.id,
        "started_at": call.started_at,
        "ended_at": datetime.now().isoformat(timespec="seconds"),
        "duration_s": int(time.time() - call.started),
        "outcome": outcome,
        "phone": call.phone,
        "summary": summary,
        "urgent": call.urgent,
        "transcript": transcript,
        "events": call.events,
    })
    logger.info(f"Call {call.id} saved: {outcome} — {summary}")
