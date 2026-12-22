"""The shared brain: used by both the web chat page and the Telegram bot.

answer(question, history, visitor) -> {"answer", "sources", "model"}
Raises AssistantError with a friendly message when it can't answer.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

from llm import AllModelsBusy, ModelChain  # noqa: E402
from research import gather_context, keywords  # noqa: E402

log = logging.getLogger("hcm.assistant")

BASE_DIR = Path(__file__).resolve().parent
SYSTEM_PROMPT = (BASE_DIR / "system_prompt.md").read_text(encoding="utf-8")

QUESTIONS_PER_HOUR = int(os.getenv("QUESTIONS_PER_HOUR", "40"))  # per visitor; 0 = no limit
MAX_QUESTION_CHARS = 4000
HISTORY_MESSAGES = 6          # last 3 questions and answers
HISTORY_CHARS = 1200          # each earlier message is shortened to this
CONTINUE_RE = re.compile(r"^\s*(please\s+)?(continue|go on|carry on|keep going|more|rest of it|finish( it)?)\b", re.I)

chain = ModelChain()

_visits: dict[str, deque] = defaultdict(deque)
_visits_lock = threading.Lock()


class AssistantError(Exception):
    """A problem to show to the person asking. status is the matching HTTP code."""

    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.message = message
        self.status = status


def check_rate(visitor: str) -> None:
    if QUESTIONS_PER_HOUR <= 0:
        return
    now = time.time()
    with _visits_lock:
        q = _visits[visitor]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= QUESTIONS_PER_HOUR:
            wait = int(3600 - (now - q[0])) // 60 + 1
            raise AssistantError(
                f"You've asked {QUESTIONS_PER_HOUR} questions this hour. "
                f"Please try again in about {wait} minutes.",
                status=429,
            )
        q.append(now)
        if len(_visits) > 5000:  # forget old visitors
            for key in [k for k, v in _visits.items() if not v][:1000]:
                _visits.pop(key, None)


def search_query(question: str, history: list[dict]) -> str:
    # Short follow-ups ("in redwood", "hdl template please") need the earlier question for context.
    if len(keywords(question)) < 5:
        previous = [t.get("content", "") for t in history if t.get("role") == "user"]
        if previous:
            return f"{previous[-1][:300]} {question}"
    return question


ROLE_PATTERNS = [
    ("an HR specialist or HR administrator",
     "My Client Groups (Quick Actions, Show More, or searching for the person)",
     re.compile(r"\b(hr|human resources?)\s*(admin|administrator|specialist|analyst|executive|manager|team|user|rep|representative|bp|business partner|generalist|ops|operations)s?\b"
                r"|\bhrbp\b|\bas (an? )?hr\b|\bhr (role|access|side|view)\b", re.I)),
    ("a line manager",
     "My Team, for their own direct and indirect reports",
     re.compile(r"\b(line|people|direct|reporting) manager\b|\bas (an? |the )?manager\b|\bmanager (role|self[- ]service|view)\b|\bmy team (page|area|tab|work area)\b", re.I)),
    ("an employee",
     "Me (employee self-service), for themselves",
     re.compile(r"\bas (an? )?(employee|worker)\b|\bemployee self[- ]service\b|\bfor myself\b|\bmy own (balance|absence|salary|payslip|details)", re.I)),
    ("an implementer or application administrator",
     "Setup and Maintenance and Tools",
     re.compile(r"\b(implementer|implementation consultant|functional consultant|application administrator|app admin|system admin(istrator)?)\b", re.I)),
]


def detect_role(question: str, history: list[dict]) -> tuple[str, str] | None:
    """The role the person says they are asking as, from this question or earlier ones."""
    texts = [question] + [t.get("content", "") for t in reversed(history) if t.get("role") == "user"]
    for text in texts:
        for name, area, pattern in ROLE_PATTERNS:
            if pattern.search(text or ""):
                return name, area
    return None


def build_messages(question: str, history: list[dict], context: str) -> list[dict]:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    recent = history[-HISTORY_MESSAGES:]
    wants_more = bool(CONTINUE_RE.match(question))
    for i, turn in enumerate(recent):
        role = turn.get("role")
        text = (turn.get("content") or "").strip()
        if role not in {"user", "assistant"} or not text:
            continue
        if len(text) > HISTORY_CHARS:
            is_last_answer = role == "assistant" and i == len(recent) - 1
            if wants_more and is_last_answer:
                # "continue": show where the previous answer stopped.
                text = "[...] " + text[-HISTORY_CHARS:]
            else:
                text = text[:HISTORY_CHARS] + " [...]"
        messages.append({"role": role, "content": text})
    # Models expect user/assistant to alternate; drop a leading assistant turn and a trailing user turn.
    while len(messages) > 1 and messages[1]["role"] == "assistant":
        messages.pop(1)
    if len(messages) > 1 and messages[-1]["role"] == "user":
        messages.pop()

    content = question
    role = detect_role(question, history)
    if role:
        name, area = role
        content += (
            f"\n\n[Private instruction, never mention it: the person is {name}. Write the steps for that role, "
            f"which usually start from {area}. Don't comment on roles or explain what you left out. "
            f"Still include the usual 'Before you start' prerequisites, such as the job roles and privileges needed.]"
        )
    if context:
        content += (
            "\n\n---\nReference material found for this question (may be incomplete; "
            "use what is relevant and cite its links):\n\n" + context
        )
    messages.append({"role": "user", "content": content})
    return messages


# ---------------------------------------------------------------- tidy answers
VERSION = "2026-12-22.5"

_ROLE_WORDS = r"(hr|human resources?|specialist|administrator|admin|line manager|manager|employee)"
_ROLE_HEADING = re.compile(
    r"^\s*[#>*_\s]*\(?\s*answer\s*(?:[-\u2013\u2014:(]|\bwritten\b|\bfor\b|\bis\b)[^\n]*\b" + _ROLE_WORDS + r"\b",
    re.I,
)
_ROLE_REMARK = re.compile(
    r"(written for|you asked for|only that is shown|only the [^.\n]{0,40} path|would (use|work from|go to)\s+(my team|me\b)"
    r"|if (you are|you're|you need)[^.\n]{0,60}\b(manager|employee)\b[^.\n]{0,80}\b(my team|me)\b"
    r"|typical entry point for hr)",
    re.I,
)


def tidy(text: str) -> str:
    """Remove remarks about which role an answer is written for. Free models add them despite instructions."""
    kept = []
    for line in text.split("\n"):
        short = len(line) < 400
        if len(line) < 90 and _ROLE_HEADING.match(line):  # a short heading like "Answer - HR Specialist"
            continue
        if short and _ROLE_REMARK.search(line) and not re.match(r"^\s*(\d+[.)]|[-*\u2022])\s", line):
            continue
        kept.append(line)
    out = "\n".join(kept)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out or text


def answer(question: str, history: list[dict], visitor: str) -> dict:
    question = (question or "").strip()
    if not question:
        raise AssistantError("Please type a question.", status=400)
    if len(question) > MAX_QUESTION_CHARS:
        raise AssistantError(f"Please keep questions under {MAX_QUESTION_CHARS} characters.", status=400)
    if not chain.configured():
        raise AssistantError("The assistant isn't set up yet: no AI keys have been added.", status=503)

    check_rate(visitor)

    started = time.time()
    research = gather_context(search_query(question, history))
    messages = build_messages(question, history, research["context"])

    try:
        text, model = chain.complete(messages)
    except AllModelsBusy as busy:
        minutes = max(1, round(busy.wait_seconds / 60))
        raise AssistantError(
            "All the free AI models are busy or have used today's free allowance. "
            f"Please try again in about {minutes} minute{'s' if minutes != 1 else ''}.",
            status=503,
        ) from busy

    log.info("answered in %.1fs with %s (%d sources)", time.time() - started, model, len(research["sources"]))
    return {"answer": tidy(text), "sources": research["sources"], "model": model}
