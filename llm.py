"""Free AI models with automatic fallback.

The app tries the models in MODEL_CHAIN in order. If one is out of free quota,
slow, down or retired, it rests that model for a while and moves to the next,
so people using the link keep getting answers.

Every provider here has a free tier that needs no card. Don't add a card to
these accounts, and they can never charge you.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass

import openai

log = logging.getLogger("hcm.llm")

PROVIDERS = {
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "key_env": "GEMINI_API_KEY",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "key_env": "OPENROUTER_API_KEY",
    },
    # Optional: any other OpenAI-compatible service, set CUSTOM_BASE_URL and CUSTOM_API_KEY.
    "custom": {
        "base_url": os.getenv("CUSTOM_BASE_URL", ""),
        "key_env": "CUSTOM_API_KEY",
    },
}

DEFAULT_CHAIN = (
    "groq:openai/gpt-oss-120b,"
    "groq:qwen/qwen3.8-27b,"
    "gemini:gemini-3.8-flash,"
    "groq:openai/gpt-oss-20b,"
    "openrouter:openrouter/free"
)

MAX_ANSWER_TOKENS = int(os.getenv("MAX_ANSWER_TOKENS", "2500"))
REQUEST_TIMEOUT = float(os.getenv("MODEL_TIMEOUT_SECONDS", "60"))

# How long a model rests after each kind of failure (seconds).
REST_RATE_LIMIT = 60
REST_SERVER_ERROR = 30
REST_BAD_KEY_OR_MODEL = 6 * 3600
MAX_REST = 24 * 3600


class AllModelsBusy(Exception):
    def __init__(self, wait_seconds: int):
        super().__init__(f"All models are resting; try again in about {wait_seconds} seconds.")
        self.wait_seconds = wait_seconds


@dataclass
class ModelSlot:
    provider: str
    model: str
    client: openai.OpenAI
    extra: dict
    rest_until: float = 0.0
    last_error: str = ""
    answered: int = 0

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


def _extra_params(provider: str, model: str) -> dict:
    # Keep "thinking" short on reasoning models so the free token budget lasts longer.
    if provider == "groq" and "gpt-oss" in model:
        return {"reasoning_effort": "low"}
    if provider == "gemini":
        return {"reasoning_effort": "low"}
    return {}


def build_chain() -> list[ModelSlot]:
    chain: list[ModelSlot] = []
    for item in os.getenv("MODEL_CHAIN", DEFAULT_CHAIN).split(","):
        item = item.strip()
        if ":" not in item:
            continue
        provider, model = item.split(":", 1)
        provider, model = provider.strip().lower(), model.strip()
        cfg = PROVIDERS.get(provider)
        if not cfg or not cfg["base_url"]:
            log.warning("Unknown provider in MODEL_CHAIN: %s", provider)
            continue
        key = os.getenv(cfg["key_env"], "").strip()
        if not key:
            continue  # provider not set up: skip quietly
        client = openai.OpenAI(
            api_key=key,
            base_url=cfg["base_url"],
            max_retries=0,
            timeout=REQUEST_TIMEOUT,
        )
        chain.append(ModelSlot(provider, model, client, _extra_params(provider, model)))
    return chain


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def _clean(text: str) -> str:
    return _THINK.sub("", text or "").strip()


def _retry_after(exc: Exception) -> float | None:
    resp = getattr(exc, "response", None)
    if resp is None:
        return None
    for name in ("retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        value = resp.headers.get(name)
        if not value:
            continue
        try:
            return float(value)
        except ValueError:
            # Groq style "2m59.56s" / "7.66s"
            m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", value.strip())
            if m and any(m.groups()):
                h, mi, s = (float(g) if g else 0.0 for g in m.groups())
                return h * 3600 + mi * 60 + s
    return None


class ModelChain:
    def __init__(self) -> None:
        self.slots = build_chain()
        self.lock = threading.Lock()

    def configured(self) -> bool:
        return bool(self.slots)

    def _rest(self, slot: ModelSlot, seconds: float, reason: str) -> None:
        seconds = max(5.0, min(seconds, MAX_REST))
        with self.lock:
            slot.rest_until = max(slot.rest_until, time.time() + seconds)
            slot.last_error = reason[:200]
        log.warning("%s resting %ds: %s", slot.label, seconds, reason[:200])

    def status(self) -> list[dict]:
        now = time.time()
        return [
            {
                "model": s.label,
                "available": s.rest_until <= now,
                "rests_for_seconds": max(0, int(s.rest_until - now)),
                "answered": s.answered,
                "last_error": s.last_error,
            }
            for s in self.slots
        ]

    def complete(self, messages: list[dict]) -> tuple[str, str]:
        """Return (answer, model_label). Raises AllModelsBusy if nothing could answer."""
        if not self.slots:
            raise RuntimeError("No AI provider keys are set. Add GROQ_API_KEY, GEMINI_API_KEY or OPENROUTER_API_KEY.")

        for slot in self.slots:
            if slot.rest_until > time.time():
                continue
            params = dict(slot.extra)
            for attempt in range(2):  # second attempt only drops optional parameters
                try:
                    resp = slot.client.chat.completions.create(
                        model=slot.model,
                        messages=messages,
                        max_tokens=MAX_ANSWER_TOKENS,
                        temperature=0.2,
                        **params,
                    )
                    choice = resp.choices[0] if resp.choices else None
                    text = _clean(choice.message.content if choice else "")
                    if not text:
                        self._rest(slot, REST_SERVER_ERROR, "empty answer")
                        break
                    if getattr(choice, "finish_reason", "") == "length":
                        text += "\n\n*(This answer was cut off because it was long. Ask \"continue\" to get the rest.)*"
                    slot.answered += 1
                    return text, slot.label
                except openai.RateLimitError as exc:
                    self._rest(slot, _retry_after(exc) or REST_RATE_LIMIT, f"rate limit: {exc}")
                    break
                except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as exc:
                    self._rest(slot, REST_BAD_KEY_OR_MODEL, f"key or model problem: {exc}")
                    break
                except openai.BadRequestError as exc:
                    if params and attempt == 0:
                        params = {}
                        continue
                    self._rest(slot, REST_SERVER_ERROR, f"bad request: {exc}")
                    break
                except openai.APIStatusError as exc:
                    code = getattr(exc, "status_code", 0)
                    if code == 413:  # request bigger than this model's per-minute token budget
                        self._rest(slot, REST_RATE_LIMIT, "request too large for current token limit")
                    else:
                        self._rest(slot, REST_SERVER_ERROR, f"HTTP {code}: {exc}")
                    break
                except (openai.APIConnectionError, openai.APITimeoutError) as exc:
                    self._rest(slot, REST_SERVER_ERROR, f"connection: {exc}")
                    break
                except Exception as exc:  # never let one provider break the app
                    self._rest(slot, REST_SERVER_ERROR, f"unexpected: {exc}")
                    break

        wait = min((s.rest_until for s in self.slots), default=time.time() + 60) - time.time()
        raise AllModelsBusy(max(10, int(wait)))
