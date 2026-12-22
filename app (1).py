"""Oracle Fusion HCM Assistant: free web app and Telegram bot.

    uvicorn app:app --host 0.0.0.0 --port 8000

GET  /                  chat page
POST /api/ask           {"question": "...", "history": [{"role": "user"|"assistant", "content": "..."}]}
GET  /api/status        which AI models are available, and the Telegram bot's state
GET  /health            health check
POST /telegram/webhook  messages from Telegram (only when TELEGRAM_BOT_TOKEN is set)
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

from fastapi import FastAPI, Header, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

import assistant  # noqa: E402

try:  # The Telegram bot is optional: the web link works without telegram_bot.py.
    import telegram_bot  # noqa: E402
except ImportError:
    telegram_bot = None

log = logging.getLogger("hcm.app")

BASE_DIR = Path(__file__).resolve().parent
ACCESS_KEY = os.getenv("ACCESS_KEY", "").strip()  # empty = anyone with the link


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Connect the Telegram bot without delaying start-up.
    if telegram_bot:
        threading.Thread(target=telegram_bot.setup, daemon=True).start()
    yield


app = FastAPI(title="Oracle Fusion HCM Assistant", docs_url=None, redoc_url=None, lifespan=lifespan)
if telegram_bot:
    app.include_router(telegram_bot.router)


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


def _page_path() -> Path:
    # Works whether index.html is in static/ or was uploaded next to app.py.
    for candidate in (BASE_DIR / "static" / "index.html", BASE_DIR / "index.html"):
        if candidate.is_file():
            return candidate
    raise HTTPException(status_code=500, detail="index.html is missing. Upload it into the static folder.")


@app.get("/", include_in_schema=False)
def page() -> FileResponse:
    return FileResponse(_page_path(), media_type="text/html")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": assistant.VERSION, "models_configured": len(assistant.chain.slots)}


@app.get("/api/status")
def status() -> dict:
    models = assistant.chain.status()
    return {
        "version": assistant.VERSION,
        "available": sum(m["available"] for m in models),
        "models": models,
        "telegram": {
            "enabled": bool(telegram_bot and telegram_bot.state["enabled"]),
            "bot": ("@" + telegram_bot.state["username"]) if telegram_bot and telegram_bot.state["username"] else "",
            "webhook": telegram_bot.state["webhook"] if telegram_bot else "not installed",
        },
    }


@app.post("/api/ask")
def ask(req: AskRequest, request: Request, x_access_key: str = Header(default="")) -> dict:
    if ACCESS_KEY and x_access_key != ACCESS_KEY:
        raise HTTPException(status_code=401, detail="Access key needed.")
    history = [{"role": t.role, "content": t.content} for t in req.history]
    try:
        return assistant.answer(req.question, history, visitor=f"web:{_client_ip(request)}")
    except assistant.AssistantError as err:
        raise HTTPException(status_code=err.status, detail=err.message) from err
