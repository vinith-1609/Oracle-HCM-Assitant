"""Oracle Fusion HCM Assistant: free web app.

    uvicorn app:app --host 0.0.0.0 --port 8000

GET  /            chat page
POST /api/ask     {"question": "...", "history": [{"role": "user"|"assistant", "content": "..."}]}
GET  /api/status  which AI models are available right now
GET  /health      health check
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

from llm import AllModelsBusy, ModelChain  # noqa: E402
from research import gather_context, keywords  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("hcm.app")

BASE_DIR = Path(__file__).resolve().parent
SYSTEM_PROMPT = (BASE_DIR / "system_prompt.md").read_text(encoding="utf-8")

ACCESS_KEY = os.getenv("ACCESS_KEY", "").strip()            # empty = anyone with the link
QUESTIONS_PER_HOUR = int(os.getenv("QUESTIONS_PER_HOUR", "40"))  # per visitor; 0 = no limit
MAX_QUESTION_CHARS = 4000
HISTORY_MESSAGES = 6          # last 3 questions and answers
HISTORY_CHARS = 1200          # each earlier message is shortened to this

app = FastAPI(title="Oracle Fusion HCM Assistant", docs_url=None, redoc_url=None)
chain = ModelChain()

_visits: dict[str, deque] = defaultdict(deque)
_visits_lock = threading.Lock()


class Turn(BaseModel):
    role: str
    content: str


class AskRequest(BaseModel):
    question: str
    history: list[Turn] = Field(default_factory=list)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate(ip: str) -> None:
    if QUESTIONS_PER_HOUR <= 0:
        return
    now = time.time()
    with _visits_lock:
        q = _visits[ip]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= QUESTIONS_PER_HOUR:
            wait = int(3600 - (now - q[0])) // 60 + 1
            raise HTTPException(
                status_code=429,
                detail=f"You've asked {QUESTIONS_PER_HOUR} questions this hour. Please try again in about {wait} minutes.",
            )
        q.append(now)
        if len(_visits) > 5000:  # forget old visitors
            for key in [k for k, v in _visits.items() if not v][:1000]:
                _visits.pop(key, None)


def _search_query(question: str, history: list[Turn]) -> str:
    # Short follow-ups ("in redwood", "hdl template please") need the earlier question for context.
    if len(keywords(question)) < 5:
        previous = [t.content for t in history if t.role == "user"]
        if previous:
            return f"{previous[-1][:300]} {question}"
    return question


def _build_messages(question: str, history: list[Turn], context: str) -> list[dict]:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for turn in history[-HISTORY_MESSAGES:]:
        if turn.role not in {"user", "assistant"} or not turn.content.strip():
            continue
        text = turn.content.strip()
        if len(text) > HISTORY_CHARS:
            text = text[:HISTORY_CHARS] + " [...]"
        messages.append({"role": turn.role, "content": text})
    # Models expect user/assistant to alternate; drop a leading assistant turn if any.
    while len(messages) > 1 and messages[1]["role"] == "assistant":
        messages.pop(1)
    if len(messages) > 1 and messages[-1]["role"] == "user":
        messages.pop()

    content = question
    if context:
        content += (
            "\n\n---\nReference material found for this question (may be incomplete; "
            "use what is relevant and cite its links):\n\n" + context
        )
    messages.append({"role": "user", "content": content})
    return messages


@app.get("/", include_in_schema=False)
def page() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html", media_type="text/html")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "models_configured": len(chain.slots)}


@app.get("/api/status")
def status() -> dict:
    models = chain.status()
    return {"available": sum(m["available"] for m in models), "models": models}


@app.post("/api/ask")
def ask(req: AskRequest, request: Request, x_access_key: str = Header(default="")) -> dict:
    if ACCESS_KEY and x_access_key != ACCESS_KEY:
        raise HTTPException(status_code=401, detail="Access key needed.")

    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Please type a question.")
    if len(question) > MAX_QUESTION_CHARS:
        raise HTTPException(status_code=400, detail=f"Please keep questions under {MAX_QUESTION_CHARS} characters.")
    if not chain.configured():
        raise HTTPException(status_code=503, detail="The assistant isn't set up yet: no AI keys have been added.")

    _check_rate(_client_ip(request))

    started = time.time()
    research = gather_context(_search_query(question, req.history))
    messages = _build_messages(question, req.history, research["context"])

    try:
        answer, model = chain.complete(messages)
    except AllModelsBusy as busy:
        minutes = max(1, round(busy.wait_seconds / 60))
        raise HTTPException(
            status_code=503,
            detail=(
                "All the free AI models are busy or have used today's free allowance. "
                f"Please try again in about {minutes} minute{'s' if minutes != 1 else ''}."
            ),
        ) from busy

    log.info("answered in %.1fs with %s (%d sources)", time.time() - started, model, len(research["sources"]))
    return {"answer": answer, "sources": research["sources"], "model": model}
