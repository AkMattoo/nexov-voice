# Latency: getting Maya under 1.5 s

**What's measured:** time from the moment the caller stops speaking to the moment Maya's first audio is sent. This is Pipecat's `UserBotLatencyObserver`, logged as `⏱ user stopped -> bot audio` in the backend terminal and shown live on the phone screen.

## Where the time went (before)

One turn is: VAD detects silence → STT finalises the transcript → LLM generates the first words → TTS produces the first audio.

The slow part was the LLM, and it was slow **twice** on the turns that mattered most:

- **Slot questions needed two LLM calls.** Caller asks "when is Dr. Mehta free?" → LLM decides to call `check_doctor_availability` → DB returns in about 1 ms → **LLM is called again** to turn the result into speech. The database was never the bottleneck. The second round trip was.
- **Bookings needed two LLM calls** for the same reason: tool call, then a second call to word the confirmation.
- **Free-tier Gemini adds queuing**, and 429 / 503 errors caused multi-second stalls or dead turns.
- **Segmented STT** only uploaded audio after the caller finished, which added about a second per turn.

## What I changed

1. **Availability in the prompt.** A compact list of every open slot for the next four working days (~1.5 KB) is part of the system prompt and refreshed after every booking change (`LLMUpdateSettingsFrame`). Slot questions are now one LLM call with no tool call.
2. **Fixed confirmations.** After a successful book / reschedule / cancel, the handler speaks a templated line (`TTSSpeakFrame`) and returns the result with `run_llm=False`, so there's no second LLM call. Failures still go back to the LLM so it can recover naturally.
3. **Gemini → Groq failover.** Pipecat's built-in failover only triggers when a service becomes unusable, which a 429 doesn't do. A small custom strategy (`QuotaFailover`) switches on quota and overload errors and re-runs the turn on Groq. End-of-call summaries also go to Groq first, saving Gemini's daily quota for live calls.
4. **Streaming STT.** ElevenLabs Scribe realtime transcribes while the caller talks; the local Silero VAD commits after 0.3 s of silence. Doctor names are passed as key terms to improve recognition.
5. **Short replies.** The prompt asks for one or two short sentences, so the first sentence reaches TTS sooner.

## Results

Measured with Pipecat's `UserBotLatencyObserver` (caller stops speaking → Maya's first audio), from the `latency.log` the backend writes. Windows laptop in India, free tiers, calling US-hosted APIs. The first reply of each call is excluded because it includes connection warm-up.

The round 1 build had no per-turn timer, so "before" is the first measured run on 30 Nov. That run already had availability in the prompt, but still used Pipecat's Smart Turn detector, Groq's default retries and Gemini's 20 s timeout. The original round 1 build was slower than this, because slot questions needed an extra LLM call.

| | Before (first measured run, 30 Nov) | After (1 Dec) |
|---|---|---|
| Median reply | ~1.9 s | **1.39 s** |
| Average reply | 1.9 s (1.54–2.65 s) | **1.36 s** |
| Best reply | 1.54 s | **1.11 s** |
| Replies under 1.5 s | 0 of 7 | **7 of 8** (worst 1.51 s) |
| Worst-case stalls | 12–22 s (rate limits / Gemini timeouts) | **none** |
| Slot question ("when is Dr. Mehta free?") | two LLM calls plus a tool call | one LLM call |

Per-step time to first output on a typical turn after the changes:

| Step | Before | After |
|---|---|---|
| Speech-to-text (end of speech → final transcript) | 0.65 s | 0.54 s |
| LLM (first token) | 0.45–12 s | 0.23–0.48 s |
| Text-to-speech (first audio) | 0.25 s | 0.27 s |

### What each fix bought

- **Removing the Smart Turn wait** (Pipecat's default turn detector) and using a 0.2 s speech timeout: the largest single gain on normal turns.
- **Slots in the prompt + fixed confirmations:** slot questions and bookings are one LLM round trip instead of two.
- **Fast-fail Groq client + Groq backup model + 4 s Gemini timeout:** removed the 5–22 s stalls caused by free-tier rate limits and the client's silent retries.
- **Context trimming** (last 10 messages): smaller requests, so long calls stay under Groq's tokens-per-minute limit.
- **Token streaming into ElevenLabs** instead of waiting for whole sentences.
- **VAD stop 0.3 → 0.2 s:** speech-to-text finalises about 0.1 s sooner.
- **Turn timeout 0.2 → 0.05 s:** VAD has already waited for silence, so a second long wait after the final transcript was pure delay.
- **Llama 3.1 8B Instant as the main model** (gpt-oss-20b as backup): no reasoning step before the first token.

Final settings (`backend/.env`): `LLM_PROVIDER=groq`, `GROQ_MODEL=llama-3.1-8b-instant`, `GROQ_BACKUP_MODEL=openai/gpt-oss-20b`, `VAD_STOP_SECS=0.2`, `TURN_TIMEOUT=0.05`. Tested with English-only replies and a full booking.

The remaining time is mostly network: speech-to-text (~0.54 s) and the LLM (~0.25–0.45 s) each cross from India to US-hosted APIs. Running the backend in a US region should take roughly 0.3 s off each turn, to about 1.0–1.1 s.

## What would get it lower still

- **Paid LLM tier or a dedicated Groq model.** Free-tier queuing is the largest remaining variable.
- **Deploy near the APIs.** Running the server in a US region removes the India ↔ US round trip on every service call.
- **Speech-to-speech models** (Gemini Live, via Pipecat) for sub-second turns, at the cost of replacing ElevenLabs.
- **Smart turn detection** instead of a fixed silence timeout, so short answers like "yes" end the turn faster without cutting people off.
