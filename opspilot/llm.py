"""OpsPilot's single doorway to the LLM: model routing, fallback, JSON answers and token counting.

* Groq is called through its OpenAI-compatible API: the standard `openai` library,
  pointed at Groq's address.
* Routing: two tiers. "fast" is for routine steps (investigators reading tool
  results); "smart" is for hard reasoning (forming and testing hypotheses).
  Like giving routine work to a junior and hard problems to a senior.
* Fallback: on the free plan each model has its own rate limit. If a model says
  "too many requests", it is put on a cooldown for as long as Groq asks, and the
  next model in the tier's list is used meanwhile. Only if every model is cooling
  down do we wait, and never past a fixed deadline.
* Every call's tokens are counted, so each investigation can report its cost.

Check your setup:  uv run python -m opspilot.llm
"""

import asyncio
import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field

from dotenv import load_dotenv
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, RateLimitError
from pydantic import BaseModel, ValidationError

from opspilot.config import PROJECT_DIR

load_dotenv(PROJECT_DIR / ".env")

GROQ_URL = "https://api.groq.com/openai/v1"
# Models in order of preference. Every tier lists all three, so a busy model never stalls
# an investigation: the smart tier would rather use a smaller model than wait minutes.
TIERS = {
    "smart": ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
    "fast": ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"],
}
# gpt-oss models "think" before answering; this sets how hard. Less thinking = fewer tokens.
REASONING_EFFORT = {"openai/gpt-oss-120b": "medium", "openai/gpt-oss-20b": "low"}
# Upper limit on each reply (thinking included). The free plan allows 8,000 tokens per minute
# per model, question and answer together, so every request must stay well under that.
MAX_OUTPUT_TOKENS = {"fast": 1500, "smart": 2500}
MAX_WAIT_SECONDS = 180  # give up if every model stays busy this long
REQUEST_TIMEOUT_SECONDS = 45  # a free-plan request that hangs longer than this is abandoned...
TIMEOUT_COOLDOWN_SECONDS = 30  # ...and that model is rested briefly while the others take over


class DailyLimitReached(RuntimeError):
    """Every model of a tier has used up its daily allowance. Waiting minutes won't help; try again later."""


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls_per_model: Counter = field(default_factory=Counter)
    fallbacks: int = 0  # times a model was busy or failing and the next one was used
    timeouts: int = 0  # requests abandoned because the model took too long to answer
    seconds_waiting: float = 0.0  # time spent waiting because every model was busy
    rate_limit_messages: list[str] = field(default_factory=list)  # what Groq said, to tell per-minute from per-day limits

    def summary(self) -> dict:
        return {
            "llm_calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "calls_per_model": dict(self.calls_per_model),
            "fallbacks": self.fallbacks,
            "timeouts": self.timeouts,
            "seconds_waiting_for_rate_limits": round(self.seconds_waiting, 1),
            "rate_limit_messages": self.rate_limit_messages[-5:],
        }


class LLM:
    def __init__(self):
        key = os.environ.get("GROQ_API_KEY")
        if not key:
            raise RuntimeError("GROQ_API_KEY is missing: put it in the .env file in the project folder")
        # max_retries=0: we handle retries ourselves, by switching models instead of waiting.
        self.client = AsyncOpenAI(api_key=key, base_url=GROQ_URL, max_retries=0, timeout=REQUEST_TIMEOUT_SECONDS)
        self.usage = Usage()
        self.cooldown_until: dict[str, float] = {}  # model -> time it may be used again
        self.used_up_today: set[str] = set()  # models that hit a per-day limit: skip them entirely

    async def chat(self, messages: list[dict], tier: str = "fast", tools: list[dict] | None = None, json_mode: bool = False):
        """Send a conversation; return the model's reply message (text and/or tool calls)."""
        deadline = time.monotonic() + MAX_WAIT_SECONDS
        while True:
            if all(model in self.used_up_today for model in TIERS[tier]):
                raise DailyLimitReached(f"every {tier} model has used up its daily limit: {self.usage.rate_limit_messages[-1:]}")
            for model in TIERS[tier]:
                if model in self.used_up_today or self.cooldown_until.get(model, 0) > time.monotonic():
                    continue
                options = {
                    "model": model,
                    "messages": messages,
                    "temperature": 0.2,
                    "max_completion_tokens": MAX_OUTPUT_TOKENS[tier],
                }
                if tools:
                    options["tools"] = tools
                if json_mode:
                    options["response_format"] = {"type": "json_object"}
                if model in REASONING_EFFORT:
                    options["reasoning_effort"] = REASONING_EFFORT[model]
                try:
                    reply = await self.client.chat.completions.create(**options)
                except RateLimitError as exc:
                    message = _message(exc)
                    self.cooldown_until[model] = time.monotonic() + _retry_after(exc)
                    self.usage.rate_limit_messages.append(f"{model}: {message}")
                    self.usage.fallbacks += 1
                    if "per day" in message.lower() or "(tpd)" in message.lower() or "(rpd)" in message.lower():
                        self.used_up_today.add(model)  # a daily limit: no point waiting for this model today
                    continue
                except APITimeoutError:
                    self.cooldown_until[model] = time.monotonic() + TIMEOUT_COOLDOWN_SECONDS
                    self.usage.timeouts += 1
                    self.usage.fallbacks += 1
                    continue
                except APIConnectionError:
                    self.usage.fallbacks += 1
                    continue
                except APIStatusError as exc:
                    if exc.status_code == 413:
                        raise RuntimeError(
                            "request too large for the free plan's 8,000 tokens per minute; shorten the conversation"
                        ) from exc
                    if exc.status_code >= 500 or "tool" in str(exc.message).lower():
                        # Server trouble, or the model produced a broken tool call: try the next model.
                        self.usage.fallbacks += 1
                        continue
                    raise
                self.usage.calls += 1
                self.usage.calls_per_model[model] += 1
                if reply.usage:
                    self.usage.prompt_tokens += reply.usage.prompt_tokens
                    self.usage.completion_tokens += reply.usage.completion_tokens
                return reply.choices[0].message
            # Every usable model is cooling down or failing: wait for the first one to be free again.
            free_at = min((self.cooldown_until.get(m, 0) for m in TIERS[tier] if m not in self.used_up_today), default=0)
            wait = max(1.0, free_at - time.monotonic())
            if time.monotonic() + wait > deadline:
                raise RuntimeError(
                    f"every model is rate-limited for more than {MAX_WAIT_SECONDS} s; "
                    f"Groq said: {self.usage.rate_limit_messages[-1:] or 'nothing'}"
                )
            self.usage.seconds_waiting += wait
            await asyncio.sleep(wait)

    async def structured(self, messages: list[dict], schema: type[BaseModel], tier: str = "smart") -> BaseModel:
        """Get an answer as a filled-in form: JSON matching `schema`, checked by Pydantic.
        If the answer doesn't fit, the model is shown its mistake and asked again (at most 3 tries)."""
        ask = {
            "role": "user",
            "content": "Reply with ONLY a JSON object that follows this JSON schema, with no other text:\n"
            + json.dumps(schema.model_json_schema()),
        }
        attempt = [*messages, ask]
        for _ in range(3):
            reply = await self.chat(attempt, tier, json_mode=True)
            text = reply.content or ""
            try:
                return schema.model_validate_json(_json_part(text))
            except (ValidationError, ValueError) as exc:
                attempt += [
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": f"That JSON was not valid: {exc}. Reply with ONLY the corrected JSON."},
                ]
        raise RuntimeError(f"the model did not produce a valid {schema.__name__} after 3 tries")


def _retry_after(exc: RateLimitError) -> float:
    """How long Groq asks us to wait, from its retry-after header (default 5 s)."""
    try:
        return max(1.0, float(exc.response.headers.get("retry-after", 5)))
    except (TypeError, ValueError):
        return 5.0


def _message(exc: APIStatusError) -> str:
    """Groq's explanation, e.g. 'Rate limit reached ... on tokens per day (TPD): Limit 200000 ...'."""
    try:
        return str(exc.body.get("message", exc.message))[:300]
    except AttributeError:
        return str(exc.message)[:300]


def _json_part(text: str) -> str:
    """Models sometimes wrap JSON in ```json fences or add a sentence; keep only the {...} part."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object found in the reply")
    return text[start : end + 1]


async def _self_test() -> None:
    """Check the key works, tool calling works on each model, and show the free-plan limits."""
    llm = LLM()
    tool = {
        "type": "function",
        "function": {
            "name": "get_error_rate",
            "description": "Error rate of a service",
            "parameters": {"type": "object", "properties": {"service": {"type": "string"}}, "required": ["service"]},
        },
    }
    for model in dict.fromkeys(TIERS["smart"] + TIERS["fast"]):
        options = {"model": model, "messages": [{"role": "user", "content": "What is the error rate of payments?"}], "tools": [tool]}
        raw = await llm.client.chat.completions.with_raw_response.create(**options)
        message = raw.parse().choices[0].message
        called = message.tool_calls[0].function if message.tool_calls else None
        h = raw.headers
        print(
            f"{model:<24} tool call: {called.name + called.arguments if called else 'NONE'}\n"
            f"{'':<24} limits: {h.get('x-ratelimit-limit-tokens')} tokens/minute, {h.get('x-ratelimit-limit-requests')} requests/day"
        )


if __name__ == "__main__":
    asyncio.run(_self_test())
