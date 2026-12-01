"""One-line AI summary of a finished call, for the call log.

Runs after the call has ended, so it never affects response latency. Uses Groq when available
(to save Gemini's small free quota for live calls), then Gemini, then a plain fallback.
"""

import os

from loguru import logger

PROMPT = (
    "Summarise this clinic phone call for the front desk in one sentence, max 22 words. "
    "Who called, what they wanted, what happened. No preamble.\n\n"
)


async def _groq(text: str) -> str | None:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=os.environ["GROQ_API_KEY"], base_url="https://api.groq.com/openai/v1")
    r = await client.chat.completions.create(
        model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        messages=[{"role": "user", "content": PROMPT + text}],
        max_tokens=80,
    )
    return r.choices[0].message.content


async def _gemini(text: str) -> str | None:
    from google import genai

    client = genai.Client(api_key=os.environ["GOOGLE_API_KEY"])
    r = await client.aio.models.generate_content(
        model=os.getenv("SUMMARY_MODEL") or os.getenv("GEMINI_MODEL") or "gemini-3.6-flash",
        contents=PROMPT + text,
    )
    return r.text


async def summarize(transcript: list[dict], outcome: str) -> str:
    text = "\n".join(f"{t['role']}: {t['text']}" for t in transcript)[-6000:]
    for name, fn in (("groq", _groq), ("gemini", _gemini)):
        key = "GROQ_API_KEY" if name == "groq" else "GOOGLE_API_KEY"
        if not os.getenv(key):
            continue
        try:
            line = ((await fn(text)) or "").strip().split("\n")[0]
            if line:
                return line
        except Exception as e:  # summary is nice-to-have; never break the call log
            logger.warning(f"Summary via {name} failed: {e}")
    first = next((t["text"] for t in transcript if t["role"] == "caller"), "")
    return f"Caller: “{first[:80]}” — {outcome}."
